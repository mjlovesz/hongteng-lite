import unittest

from rsi.mailbox import direct_message
from rsi.messages import (
    ArtifactRef,
    MessageEnvelope,
    MessageKind,
    MessageStatus,
    ProtocolError,
    SchemaInteractionStrategy,
    default_registry,
)


def make_action(message_type="control.stop", payload=None):
    return MessageEnvelope.action(
        run_id="run-1",
        message_type=message_type,
        payload=payload if payload is not None else {"reason": "test"},
        state_version=2,
        actor="workflow",
        recipient="anyRole",
    )


class ProtocolTests(unittest.TestCase):
    def test_envelope_json_round_trip(self):
        action = make_action()
        restored = MessageEnvelope.from_json(action.to_json())
        self.assertEqual(restored.to_dict(), action.to_dict())
        self.assertEqual(restored.kind, MessageKind.ACTION)

    def test_direct_context_uses_the_same_versioned_envelope(self):
        message = direct_message(to="任意.role-1", context="请暂停", sender="someone")
        self.assertEqual(message.kind, MessageKind.DIRECT)
        self.assertEqual(message.message_type, "agent.message")
        self.assertEqual(default_registry().validate(message).payload["context"], "请暂停")

    def test_new_information_type_only_requires_strategy_registration(self):
        registry = default_registry()
        registry.register(
            SchemaInteractionStrategy(
                "user.capacity_confirm",
                required={MessageKind.ACTION: ("question",)},
            )
        )
        action = make_action("user.capacity_confirm", {"question": "是否扩容？"})
        self.assertIs(registry.validate(action), action)

    def test_unknown_type_and_version_are_rejected(self):
        action = make_action("user.unknown", {})
        with self.assertRaisesRegex(ProtocolError, "no interaction strategy"):
            default_registry().validate(action)

    def test_completion_requires_action_correlation(self):
        with self.assertRaises(ProtocolError):
            MessageEnvelope(
                kind=MessageKind.COMPLETION,
                message_type="subagent.task",
                run_id="run-1",
                task_id="task-1",
                actor="worker",
                recipient="workflow",
                status=MessageStatus.SUCCEEDED,
                state_version=1,
            )

    def test_completion_replies_to_action_actor_without_fixed_role(self):
        action = MessageEnvelope.action(
            run_id="run-1",
            message_type="subagent.task",
            payload={
                "role": "profiler",
                "operation": "profile",
                "objective": "collect profile",
                "inputs": {},
                "output_type": "profile.result",
            },
            state_version=1,
            actor="customWorkflow",
            recipient="customMain",
            task_id="task-1",
            session_id="session-1",
        )
        default_registry().validate(action)
        completion = MessageEnvelope.completion(
            action, actor="profiler", status=MessageStatus.SUCCEEDED, payload={"output": {}}
        )
        self.assertEqual(completion.recipient, "customWorkflow")

    def test_newer_minor_protocol_preserves_unknown_fields(self):
        action = make_action()
        data = action.to_dict()
        data["protocol_version"] = "rsi.message.v1.7"
        data["future_field"] = {"enabled": True}
        restored = MessageEnvelope.from_dict(data)
        self.assertEqual(restored.protocol_version, "rsi.message.v1.7")
        self.assertEqual(restored.to_dict()["future_field"], {"enabled": True})
        self.assertEqual(MessageEnvelope.from_dict(restored.to_dict()).to_dict(), restored.to_dict())

    def test_newer_major_protocol_is_rejected(self):
        data = make_action().to_dict()
        data["protocol_version"] = "rsi.message.v2.0"
        with self.assertRaisesRegex(ProtocolError, "unsupported protocol_version"):
            MessageEnvelope.from_dict(data)

    def test_artifact_reference_has_a_minimal_validated_shape(self):
        artifact = ArtifactRef(
            kind="profile",
            uri="file:///profiles/run-1.nsys-rep",
            media_type="application/octet-stream",
            sha256="a" * 64,
            size_bytes=1024,
        )
        action = make_action()
        action.artifacts.append(artifact)
        restored = MessageEnvelope.from_json(action.to_json())
        self.assertEqual(restored.artifacts[0], artifact)
        with self.assertRaisesRegex(ProtocolError, "sha256"):
            ArtifactRef(kind="profile", uri="file:///bad", sha256="invalid")

    def test_question_and_answer_are_not_bound_to_builtin_roles(self):
        question = MessageEnvelope(
            kind=MessageKind.TASK_MESSAGE,
            message_type="subagent.question",
            run_id="run-1",
            task_id="task-1",
            session_id="session-1",
            actor="researcher",
            recipient="coordinator",
            payload={
                "question_kind": "permission",
                "target": "coordinator",
                "question": "允许吗？",
                "response_type": "permission.answer",
                "response_schema": {"required": ["allowed"]},
            },
        )
        answer = MessageEnvelope(
            kind=MessageKind.TASK_MESSAGE,
            message_type="subagent.answer",
            run_id="run-1",
            task_id="task-1",
            session_id="session-1",
            correlation_id=question.message_id,
            actor="coordinator",
            recipient="researcher",
            payload={"answer": {"allowed": True}, "source": "coordinator"},
        )
        registry = default_registry()
        self.assertIs(registry.validate(question), question)
        self.assertIs(registry.validate(answer), answer)


if __name__ == "__main__":
    unittest.main()
