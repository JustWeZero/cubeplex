from cubeplex.sandbox.manager import build_sandbox_pvc_name
from cubeplex.sandbox.scope import resolve_sandbox_target_pure


def test_instance_scope_ignores_shared_mode_and_preserves_case() -> None:
    keys = set()
    for instance in ("ai_Ab", "ai_ab"):
        target = resolve_sandbox_target_pure(
            workspace_id="ws",
            caller_user_id="user",
            workspace_sandbox_mode="workspace",
            instance_id=instance,
        )
        assert target.scope_type == "instance"
        assert target.owner_user_id == "user"
        keys.add(build_sandbox_pvc_name("cube", "ws", target.scope_type, target.scope_id))
    assert len(keys) == 2
