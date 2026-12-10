# 构建可复现与陈旧 kernel 防护

## 方法标识

- `PRIMARY_METHOD`: `CLEAN_BUILD_REPRODUCIBILITY`
- Worklog：#80、§1.4.4、§5、§6、§E、附录 `0162f7fe0`

## 优化原理

让源码变更、源文件复制、适配代码生成、kernel 编译目标和最终 `.so` 之间形成完整
依赖图。否则增量构建可能静默沿用旧 `op_kernel`，造成“代码已改但 profile 未变”或
“性能收益来自未知旧产物”的不可复现结果。

Worklog 指出 `func.cmake` 增加 `GLOB_RECURSE ... CONFIGURE_DEPENDS`、源复制
`DEPENDS ${SRC_DEPENDS}` 以及 binary target 对生成/复制完成标记的依赖；该问题还可能
解释 4 个“无源码改动却变快”的未归因项。

## 适用条件

- 修改 `csrc/`、Ascend C kernel、tiling、adapter 或生成代码；
- profile 中 kernel 名/时延与源码变更不一致；
- clean build 与 incremental build 结果不同；
- 需要发布可复现的性能或精度结论。

不应只用重新编译掩盖未建依赖的问题；应修复依赖并保存构建日志。

## 实现位置

- `csrc/cmake/func.cmake`
- `add_ops_src_copy`
- `add_bin_compile_target`
- `generate_transformer_adapt_py`
- `*_src_copy.done`
- `op_kernel`、tiling 和最终 `.so` 产物目录

## 关键代码/命令

```cmake
file(GLOB_RECURSE SRC_DEPENDS CONFIGURE_DEPENDS
     "${SRC_DIR}/*.cpp" "${SRC_DIR}/*.h")
add_custom_target(src_copy ALL
    DEPENDS ${SRC_DEPENDS})
add_dependencies(bin_target
    generate_transformer_adapt_py
    src_copy.done)
```

```bash
git merge-base --is-ancestor <commit> HEAD
git grep -l "<symbol>" -- vllm_ascend csrc
git show <commit> -- csrc/cmake/func.cmake

# 两侧都保存构建日志、so 时间戳、ELF/hash 和 kernel 元数据
cmake --build build --clean-first
```

## 性能/稳定性证据

- Worklog §1.4.4：6 个未归因项合计约 `−42.7 ms/fw`，在核实前不能计入收益；
  `0162f7fe0` 的依赖修复是唯一候选机制之一。
- 验收证据应是：clean/incremental 产物 hash 一致、profile kernel 集合一致、重复
  A/B 方向稳定；若只有一次 profile，不足以归因。

## 验证与回退

1. 删除/隔离旧 `op_kernel` 后 clean build；
2. 不改源码再次 incremental build，比较产物；
3. 修改单个 kernel，确认目标 `.so` 时间戳、hash 和 profile 变化；
4. 构建失败直接停止，不使用旧产物运行；
5. 发布时记录 commit、构建命令、编译器和产物 hash。
