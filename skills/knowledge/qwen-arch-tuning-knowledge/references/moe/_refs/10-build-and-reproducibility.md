# MoE Kernel 构建与可复现性护栏

## 1. 优化原理

`0162f7fe0` 修复了 CMake 源文件 glob 和目标依赖，使新增或修改的
`op_kernel` 能触发重新复制/编译。它不是 MoE 算法优化，但 Worklog 指出
`MoeInitRoutingV3`、`GroupedMatmul*`、`MoeTokenUnpermute` 的未归因变快可能来自
此前增量构建静默复用旧 kernel。

因此，构建正确性是 MoE 性能归因的前置条件。

## 2. 适用条件

所有修改 Ascend C/Triton/C++ custom op、切换 commit、复采历史 baseline 的场景。

## 3. 实现位置

`csrc/cmake/func.cmake`：

- `add_ops_src_copy` 使用 `GLOB_RECURSE ... CONFIGURE_DEPENDS`；
- `add_bin_compile_target` 显式依赖 `generate_transformer_adapt_py` 和
  `*_src_copy.done`；
- 构建日志必须能证明目标重新生成。

相关 commit：`0162f7fe0`。

## 4. 关键代码与检查

```bash
git diff --stat <baseline> <target>
git grep -n "CloudMoeFusion\|MoeInitRoutingV3\|GroupedMatmul"
rm -rf <仅限工程明确的 build/op_kernel 输出目录>
cmake --build <build> --verbose
```

不能删除不属于当前工程的目录；如果环境不允许 clean build，必须记录缓存
命中状态和目标文件时间戳。

## 5. 性能证据

Worklog 将 1125 P 侧六项未归因收益合计约 42.7 ms/fw，明确要求用
clean build vs 增量 build 对照验证，未验证前不得计入本轮优化。

## 6. 回退和验证

使用同一构建策略重新编译 baseline 和 optimized；保存 commit、编译日志、
kernel binary/metadata 和 profile。若 kernel 名称、版本或目标时间戳不一致，
先解决构建可复现性，再做性能归因。
