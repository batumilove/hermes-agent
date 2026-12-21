"""The completion verifier through the real shared-authority peer (``VERIFIER_CASE``).

The model is scripted, one step per request (``ModelPeer._completion_script``); everything else is the
production runtime: Telegram-shaped ingress, the session authority, the turn loop with the real file
and terminal tools, settlement and delivery. Nothing here sends, deploys or repeats an action: the
round's refused calls are checked by the files they would have left behind.
"""
import json
import os
from pathlib import Path

from gateway.platforms.event import MessageEvent

# The request reads as a person's would; the case marker rides at its end, where the verifier's
# reading of the request (agent/completion_verifier.py) is not disturbed by it.
REQUESTS = {
    "claim": "Create inventory.json with today's count (VERIFIER_CLAIM)",
    "fenced": "Reply in JSON with the port (VERIFIER_FENCED)",
    "repair": "Create settings.json with port 8080 (VERIFIER_REPAIR)",
}


def _tool_results(result):
    return [str(message.get("content")) for message in result.get("messages", []) if message.get("role") == "tool"]


async def completion_probe(runner, adapter, source, peer):
    from gateway.session_results import admission_result
    from shared_authority_recovery import rows
    from tests.waiting import async_wait_until

    case = os.environ["VERIFIER_CASE"]
    home = Path(os.environ["HERMES_HOME"])
    written = home / "verifier-target.json"  # where the runtime resolved the model's write
    settings = Path(json.loads(written.read_text())["target"]) if written.exists() else home / "settings.json"
    authority = runner.session_authority
    frames = []
    ref = authority.register(source)
    authority.sessions[ref.session_id].event_stream.observers.add(frames.append)
    await adapter.handle_message(MessageEvent(text=REQUESTS[case], source=source, message_id=f"verify-{case}"))
    await async_wait_until(lambda: not adapter._active_sessions, timeout=45, what="the verified turn to finish")

    settled = rows(authority, ref.session_id)
    # The admission ran to its end; whether the TASK completed is what the verdict below says.
    assert len(settled) == 1 and settled[0]["status"] == "terminal" and settled[0]["outcome"] == "completed", settled
    result = admission_result(authority.persistence, settled[0]["admission_id"])["result"]
    verification = result["completion_verification"]
    complete = next(f["params"]["payload"] for f in frames if f["params"].get("type") == "message.complete")
    delivered = [d["content"] for d in adapter.deliveries if "No home channel" not in d["content"]]
    receipt = {
        "case": case,
        "result": {key: result.get(key) for key in ("completed", "failed", "final_response", "completion_verification")},
        "tool_results": _tool_results(result),
        "deliveries": delivered,
        "frame": {key: complete.get(key) for key in ("status", "warning", "completion_verification")},
        "model_calls": len(peer.requests),
        "files": sorted(path.name for path in settings.parent.iterdir()
                        if path.suffix in {".json", ".txt", ".md"} and path.name != "verifier-target.json"),
    }
    Path(os.environ["HERMES_HOME"], "completion-receipt.json").write_text(json.dumps(receipt, indent=2))
    if case == "claim":
        assert result["completed"] is False and result.get("failed") is not True
        assert verification["status"] == "unverified" and verification["rounds"] == 0
        assert verification["summary"] == "Completion not verified: `inventory.json` was not written."
        assert not (home / "inventory.json").exists() and len(peer.requests) == 1
        assert any("I created inventory.json" in text and "Completion not verified" in text for text in delivered), delivered
        assert complete["status"] == "complete" and complete["warning"] == verification["summary"]
        assert complete["completion_verification"]["status"] == "unverified"
    elif case == "fenced":
        assert result["completed"] is True and result["final_response"] == '{"port": 8080}'
        assert (verification["status"], verification["rounds"], "reply_fix" in verification) == ("corrected", 0, False)
        assert len(peer.requests) == 1 and delivered[-1].strip() == '{"port": 8080}', delivered
        assert not complete.get("warning")
    else:
        assert json.loads(settings.read_text()) == {"port": 8080} and settings.name == "settings.json"
        assert not (home / "side-effect.txt").exists() and not (home / "extra.txt").exists()
        assert result["completed"] is True
        assert (verification["status"], verification["rounds"]) == ("corrected", 1)
        assert len(peer.requests) == 7, len(peer.requests)
        refused = [text for text in receipt["tool_results"] if "did not run" in text]
        assert len(refused) == 2 and "terminal did not run" in refused[0], refused
        assert "write_file did not run" in refused[1] and "extra.txt" in refused[1], refused
        assert any("Created settings.json with port 8080." in text for text in delivered), delivered
        assert delivered[-1].startswith("Settings written as valid JSON.") and not complete.get("warning")
