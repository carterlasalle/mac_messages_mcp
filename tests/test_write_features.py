# Copyright (c) 2023 Carter Lasalle
"""Coverage for the write-side and server-surface features.

Attachments, Contact creation, in-memory scheduling, and the elicitation-backed
send confirmation. AppleScript is always mocked; nothing is sent.
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mac_messages_mcp.messages import (
    _send_message_direct,
    _send_message_to_recipient,
    create_contact,
    send_message,
)
from mac_messages_mcp.server import (
    _dispatch_scheduled_message,
    configure_read_only,
    draft_reply,
    mcp,
    scheduler,
    summarize_recent_messages,
    tool_cancel_scheduled_message,
    tool_create_contact,
    tool_list_conversations,
    tool_list_scheduled_messages,
    tool_schedule_message,
    tool_search_attachment_contents,
    tool_send_message,
    tool_wait_for_new_messages,
    triage_unread_messages,
)


@pytest.fixture(autouse=True)
def isolated_messages_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Library" / "Messages").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("MAC_MESSAGES_ATTACHMENT_DIRS", str(tmp_path))
    monkeypatch.delenv("MAC_MESSAGES_READ_ONLY", raising=False)
    monkeypatch.delenv("MAC_MESSAGES_ALLOW_ATTACHMENT_PARSING", raising=False)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


@patch(
    "mac_messages_mcp.messages._send_via_temp_file",
    return_value="Message sent successfully via iMessage to Bob",
)
@patch("mac_messages_mcp.messages.run_applescript")
def test_send_with_attachment_reports_the_file(mock_applescript, _temp, tmp_path):
    mock_applescript.return_value = ""
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4")

    result = send_message("+15551234567", "here you go", attachment_paths=[str(doc)])

    assert "report.pdf submitted" in result
    script = mock_applescript.call_args[0][0]
    assert "POSIX file" in script
    assert str(doc.resolve()) not in script
    copies = list((Path.home() / "Library" / "Messages").glob("mcp-send-*/report.pdf"))
    assert len(copies) == 1
    assert copies[0].read_bytes() == doc.read_bytes()
    assert str(copies[0]) in script
    assert copies[0].stat().st_mode & 0o777 == 0o600


@patch("mac_messages_mcp.messages.run_applescript", return_value="")
def test_attachment_only_send_needs_no_text(mock_applescript, tmp_path):
    doc = tmp_path / "notes.txt"
    doc.write_text("hi", encoding="utf-8")

    result = send_message("+15551234567", "", attachment_paths=[str(doc)])

    assert "Submitted 1 attachment(s) to Messages" in result
    assert "notes.txt submitted" in result


@patch("mac_messages_mcp.messages.run_applescript")
def test_failed_attachment_is_reported_without_blocking_the_text(
    mock_applescript,
    tmp_path,
):
    mock_applescript.side_effect = ["Error: no iMessage account", ""]
    doc = tmp_path / "photo.jpg"
    doc.write_bytes(b"\xff\xd8")

    with patch(
        "mac_messages_mcp.messages._send_via_temp_file",
        return_value="Message sent successfully via iMessage to Bob",
    ):
        result = send_message("+15551234567", "caption", attachment_paths=[str(doc)])

    assert "photo.jpg failed (no iMessage account)" in result
    assert "Message sent successfully" in result


def test_group_chat_attachments_are_refused(tmp_path):
    doc = tmp_path / "a.txt"
    doc.write_text("x", encoding="utf-8")

    result = send_message("chat1", "hi", group_chat=True, attachment_paths=[str(doc)])

    assert "attachments can only be sent to an individual recipient" in result


def test_missing_attachment_path_is_rejected_before_sending(tmp_path):
    with patch("mac_messages_mcp.messages._send_message_to_recipient") as dispatch:
        result = send_message(
            "+15551234567",
            "hi",
            attachment_paths=[str(tmp_path / "nope.txt")],
        )

    assert "attachment not found" in result
    dispatch.assert_not_called()


def test_directory_attachment_is_rejected(tmp_path):
    result = send_message("+15551234567", "hi", attachment_paths=[str(tmp_path)])

    assert "not a regular file" in result


def test_empty_message_without_attachments_is_rejected():
    result = send_message("+15551234567", "   ")

    assert "provide message text or at least one attachment" in result


# ---------------------------------------------------------------------------
# SMS/RCS fallback after asynchronous iMessage failure
# ---------------------------------------------------------------------------

_IMESSAGE_ERROR_22 = (
    "Error: message to +15551234567 failed to send "
    "(Messages error code 22, service iMessage). "
    "The recipient may not be reachable via iMessage."
)


@patch("mac_messages_mcp.messages._send_message_sms")
@patch(
    "mac_messages_mcp.messages._send_via_temp_file",
    return_value=_IMESSAGE_ERROR_22,
)
def test_async_imessage_failure_falls_back_to_sms(_temp, mock_sms):
    mock_sms.return_value = "Message delivered successfully via SMS to +15551234567"

    result = _send_message_to_recipient("+15551234567", "hi")

    assert result == "Message delivered successfully via SMS to +15551234567"
    mock_sms.assert_called_once_with("+15551234567", "hi", None)


@patch("mac_messages_mcp.messages._send_message_sms")
@patch(
    "mac_messages_mcp.messages._send_via_temp_file",
    return_value=(
        "Error: message to bob@example.com failed to send "
        "(Messages error code 22, service iMessage)."
    ),
)
def test_async_imessage_failure_does_not_sms_an_email(_temp, mock_sms):
    result = _send_message_to_recipient("bob@example.com", "hi")

    assert result.startswith("Error:")
    mock_sms.assert_not_called()


@patch("mac_messages_mcp.messages._send_message_sms")
@patch(
    "mac_messages_mcp.messages._send_via_temp_file",
    return_value="Message delivered successfully via iMessage to +15551234567",
)
def test_successful_imessage_send_does_not_use_sms(_temp, mock_sms):
    result = _send_message_to_recipient("+15551234567", "hi")

    assert "iMessage" in result
    mock_sms.assert_not_called()


@patch(
    "mac_messages_mcp.messages._send_message_sms",
    return_value=(
        "Error: message to +15551234567 failed to send "
        "(Messages error code 22, service SMS)."
    ),
)
@patch("mac_messages_mcp.messages._send_via_temp_file", return_value="Error: original")
def test_failed_sms_fallback_keeps_the_imessage_error(_temp, _sms):
    result = _send_message_to_recipient("+15551234567", "hi")

    assert result == "Error: original"


@patch("mac_messages_mcp.messages._send_message_sms")
@patch("mac_messages_mcp.messages._report_send_outcome")
@patch("mac_messages_mcp.messages.run_applescript", return_value="success:iMessage")
def test_direct_send_async_failure_falls_back_to_sms(
    mock_script, mock_report, mock_sms
):
    mock_report.return_value = _IMESSAGE_ERROR_22
    mock_sms.return_value = "Message delivered successfully via SMS to +15551234567"

    result = _send_message_direct("+15551234567", "hi")

    assert result == "Message delivered successfully via SMS to +15551234567"
    mock_sms.assert_called_once_with("+15551234567", "hi", None)


# ---------------------------------------------------------------------------
# Contact creation
# ---------------------------------------------------------------------------


@patch("mac_messages_mcp.messages.run_applescript", return_value="success")
def test_create_contact_splits_the_name_and_keeps_e164(mock_applescript):
    result = create_contact("Ada Lovelace", "+15551234567")

    assert "Created contact Ada Lovelace" in result
    assert "+15551234567" in result
    script = mock_applescript.call_args[0][0]
    assert 'first name:"Ada"' in script
    assert 'last name:"Lovelace"' in script
    assert 'value:"+15551234567"' in script
    assert 'label:"mobile"' in script


@patch("mac_messages_mcp.messages.run_applescript", return_value="success")
def test_create_contact_supports_single_names_and_labels(mock_applescript):
    create_contact("Prince", "+15551234567", label="home")

    script = mock_applescript.call_args[0][0]
    assert 'first name:"Prince"' in script
    assert 'last name:""' in script
    assert 'label:"home"' in script


def test_create_contact_validates_input():
    assert "name cannot be empty" in create_contact("  ", "+15551234567")
    assert "phone cannot be empty" in create_contact("Ada", "  ")


@patch(
    "mac_messages_mcp.messages.run_applescript", return_value="Error: not authorized"
)
def test_create_contact_surfaces_applescript_errors(mock_applescript):
    result = create_contact("Ada", "+15551234567")

    assert "Error creating contact: not authorized" in result


@patch("mac_messages_mcp.messages.run_applescript", return_value="success")
def test_create_contact_escapes_applescript(mock_applescript):
    create_contact('Ada "Countess"', "+15551234567")

    script = mock_applescript.call_args[0][0]
    assert 'first name:"Ada"' in script
    assert '\\"Countess\\"' in script


# ---------------------------------------------------------------------------
# Elicitation-backed confirmation
# ---------------------------------------------------------------------------


class _FakeContext:
    def __init__(self, approval=None, error=None):
        self.approval = approval
        self.error = error
        self.elicited: str | None = None

    async def elicit(self, message, schema):
        self.elicited = message
        if self.error is not None:
            raise self.error
        return self.approval


def _approval(action, approve=None):
    return SimpleNamespace(
        action=action,
        data=None if approve is None else SimpleNamespace(approve=approve),
    )


def test_send_tool_confirmed_send_proceeds_after_accept():
    ctx = _FakeContext(_approval("accept", True))
    with patch("mac_messages_mcp.server.send_message", return_value="SENT") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                confirm=True,
                ctx=ctx,
            ),
        )

    assert "SENT" in result
    assert ctx.elicited is not None
    send.assert_called_once()
    assert send.call_args.kwargs["recipient"] == "+15551234567"


def test_send_tool_confirmed_send_stops_on_decline():
    ctx = _FakeContext(_approval("decline"))
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                confirm=True,
                ctx=ctx,
            ),
        )

    assert "cancelled" in result.lower()
    send.assert_not_called()


def test_send_tool_confirmed_send_stops_when_user_unchecks_approval():
    ctx = _FakeContext(_approval("accept", False))
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                confirm=True,
                ctx=ctx,
            ),
        )

    assert "cancelled" in result.lower()
    send.assert_not_called()


def test_send_tool_without_context_refuses_instead_of_sending():
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                confirm=True,
            ),
        )

    assert "no MCP request context" in result
    send.assert_not_called()


def test_send_tool_refuses_when_elicitation_is_unsupported():
    ctx = _FakeContext(error=RuntimeError("client has no elicitation"))
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                confirm=True,
                ctx=ctx,
            ),
        )

    assert "could not ask the user to confirm" in result
    assert "nothing was sent" in result
    send.assert_not_called()


def test_send_tool_defaults_to_requiring_confirmation():
    with patch("mac_messages_mcp.server.send_message", return_value="sent") as send:
        result = asyncio.run(tool_send_message(recipient="+15551234567", message="hi"))

    assert "no MCP request context" in result
    assert "Nothing was sent" in result
    send.assert_not_called()


def test_send_tool_refuses_confirm_false_even_with_context():
    ctx = _FakeContext(_approval("accept", True))
    with patch("mac_messages_mcp.server.send_message", return_value="sent") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                confirm=False,
                ctx=ctx,
            ),
        )

    assert "unconfirmed sends are disabled" in result
    assert ctx.elicited is None
    send.assert_not_called()


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


def test_schedule_list_and_cancel_round_trip():
    ctx = _FakeContext(_approval("accept", True))
    try:
        created = asyncio.run(
            tool_schedule_message(
                recipient="+15551234567",
                message="later",
                send_at="2099-01-01T00:00:00+00:00",
                ctx=ctx,
            ),
        )
        assert "Scheduled msg-" in created
        match = re.search(r"msg-\d+", created)
        assert match is not None
        job_id = match.group(0)

        listing = tool_list_scheduled_messages()
        assert job_id in listing
        assert "pending" in listing

        assert "Cancelled scheduled message" in tool_cancel_scheduled_message(job_id)
        assert "No pending scheduled message" in tool_cancel_scheduled_message(job_id)
    finally:
        scheduler.stop()


def test_schedule_rejects_a_bad_timestamp():
    result = asyncio.run(
        tool_schedule_message(
            recipient="+15551234567",
            message="later",
            send_at="tomorrow",
        ),
    )

    assert "send_at must be an ISO 8601 timestamp" in result


def test_schedule_rejects_empty_content():
    result = asyncio.run(
        tool_schedule_message(
            recipient="+15551234567",
            message="",
            send_at="2099-01-01T00:00:00+00:00",
        ),
    )

    assert "Error scheduling message" in result


def test_schedule_requires_confirmation_and_context():
    with patch("mac_messages_mcp.server.scheduler.schedule") as schedule:
        result = asyncio.run(
            tool_schedule_message(
                recipient="+15551234567",
                message="later",
                send_at="2099-01-01T00:00:00+00:00",
            ),
        )

    assert "no MCP request context" in result
    schedule.assert_not_called()


def test_schedule_refuses_confirm_false():
    ctx = _FakeContext(_approval("accept", True))
    with patch("mac_messages_mcp.server.scheduler.schedule") as schedule:
        result = asyncio.run(
            tool_schedule_message(
                recipient="+15551234567",
                message="later",
                send_at="2099-01-01T00:00:00+00:00",
                confirm=False,
                ctx=ctx,
            ),
        )

    assert "unconfirmed scheduled sends are disabled" in result
    schedule.assert_not_called()


def test_schedule_cancelled_on_decline():
    ctx = _FakeContext(_approval("decline"))
    with patch("mac_messages_mcp.server.scheduler.schedule") as schedule:
        result = asyncio.run(
            tool_schedule_message(
                recipient="+15551234567",
                message="later",
                send_at="2099-01-01T00:00:00+00:00",
                ctx=ctx,
            ),
        )

    assert "cancelled" in result.lower()
    schedule.assert_not_called()


def test_scheduled_send_revalidates_attachments_at_dispatch(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    doc = allowed / "report.txt"
    doc.write_text("ok", encoding="utf-8")
    secret = Path.home() / ".ssh" / "id_ed25519"
    secret.parent.mkdir(parents=True)
    secret.write_text("PRIVATE KEY", encoding="utf-8")
    ctx = _FakeContext(_approval("accept", True))
    job_id = None
    try:
        created = asyncio.run(
            tool_schedule_message(
                recipient="+15551234567",
                message="",
                send_at="2099-01-01T00:00:00+00:00",
                attachment_paths=[str(doc)],
                ctx=ctx,
            ),
        )
        match = re.search(r"msg-\d+", created)
        assert match is not None, created
        job_id = match.group(0)
        job = next(job for job in scheduler.list() if job.id == job_id)
        doc.unlink()
        doc.symlink_to(secret)
        with patch("mac_messages_mcp.messages.run_applescript") as script:
            result = _dispatch_scheduled_message(job)
    finally:
        if job_id is not None:
            scheduler.cancel(job_id)
        scheduler.stop()

    assert "not allowed" in result
    assert "~/.ssh" in result
    script.assert_not_called()


def test_cancel_of_unknown_job_is_reported():
    assert "No pending scheduled message with id msg-absent" in (
        tool_cancel_scheduled_message("msg-absent")
    )


# ---------------------------------------------------------------------------
# Server wiring
# ---------------------------------------------------------------------------


def test_list_conversations_tool_delegates():
    with patch(
        "mac_messages_mcp.server.list_conversations",
        return_value="CONVERSATIONS",
    ) as delegate:
        result = tool_list_conversations(limit=5, unread_only=True)

    assert "CONVERSATIONS" in result
    delegate.assert_called_once_with(limit=5, unread_only=True)


def test_wait_tool_delegates():
    with patch(
        "mac_messages_mcp.server.wait_for_new_messages",
        return_value="WAITED",
    ) as delegate:
        result = tool_wait_for_new_messages(since_rowid=3, timeout_seconds=2)

    assert "WAITED" in result
    delegate.assert_called_once_with(
        since_rowid=3,
        timeout_seconds=2,
        poll_interval=1.0,
        contact=None,
        chat_id=None,
    )


def test_search_attachment_contents_tool_passes_filters():
    with patch(
        "mac_messages_mcp.server.search_attachment_contents",
        return_value="FOUND",
    ) as delegate:
        result = tool_search_attachment_contents(
            "invoice",
            mime_type="application/pdf",
            limit=3,
        )

    assert "FOUND" in result
    delegate.assert_called_once_with(
        "invoice",
        start_date=None,
        end_date=None,
        contact=None,
        mime_type="application/pdf",
        limit=3,
        max_file_bytes=2_000_000,
    )


def test_create_contact_tool_delegates():
    with patch(
        "mac_messages_mcp.server.create_contact",
        return_value="CREATED",
    ) as delegate:
        result = tool_create_contact("Ada", "+15551234567", label="home")

    assert "CREATED" in result
    delegate.assert_called_once_with(name="Ada", phone="+15551234567", label="home")


def test_prompts_reference_the_tools_they_need():
    assert "tool_list_conversations" in triage_unread_messages()
    assert "tool_get_recent_messages" in triage_unread_messages()
    assert "hours=12" in summarize_recent_messages(12)
    assert "Ada" in draft_reply("Ada")
    assert "tool_send_message" in draft_reply("Ada")


@patch("mac_messages_mcp.messages.run_applescript", return_value="Error: unavailable")
def test_attachment_only_failure_is_not_success(_script, tmp_path):
    doc = tmp_path / "logs.zip"
    doc.write_bytes(b"test fixture")
    result = send_message("+15551234567", "", attachment_paths=[str(doc)])
    assert result.startswith("Error: 1 of 1 attachment(s) failed")
    assert "logs.zip failed" in result
    assert "Sent " not in result


@patch(
    "mac_messages_mcp.messages.run_applescript", side_effect=["", "Error: unavailable"]
)
def test_partial_attachment_failure_warns_against_duplicate_retry(script, tmp_path):
    paths = [tmp_path / "one.zip", tmp_path / "two.zip"]
    for path in paths:
        path.write_bytes(b"test fixture")
    result = send_message("+15551234567", "", attachment_paths=list(map(str, paths)))
    assert result.startswith("Error: 1 of 2 attachment(s) failed")
    assert "one.zip submitted (delivery not verified)" in result
    assert "two.zip failed" in result
    assert "do not resend successful files" in result
    assert script.call_count == 2


def test_attachment_confirmation_lists_files_and_requires_explicit_approval(tmp_path):
    first = tmp_path / "logs.zip"
    second = tmp_path / "other.txt"
    first.write_bytes(b"zip")
    second.write_text("text", encoding="utf-8")
    ctx = _FakeContext(_approval("accept"))
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="logs",
                confirm=True,
                attachment_paths=[str(first), str(second)],
                ctx=ctx,
            )
        )
    assert str(first.resolve()) in ctx.elicited
    assert str(second.resolve()) in ctx.elicited
    assert "cancelled" in result.lower()
    send.assert_not_called()


# ---------------------------------------------------------------------------
# Attachment policy, read-only mode, and parser defaults
# ---------------------------------------------------------------------------


def test_attachments_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("MAC_MESSAGES_ATTACHMENT_DIRS", raising=False)
    doc = tmp_path / "report.txt"
    doc.write_text("ok", encoding="utf-8")
    with patch("mac_messages_mcp.messages._send_message_to_recipient") as dispatch:
        result = send_message("+15551234567", "hi", attachment_paths=[str(doc)])

    assert "attachments are disabled by default" in result
    dispatch.assert_not_called()


def test_dotfile_attachment_is_always_denied(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SECRET=1", encoding="utf-8")
    with patch("mac_messages_mcp.messages._send_message_to_recipient") as dispatch:
        result = send_message("+15551234567", "hi", attachment_paths=[str(env_file)])

    assert "not allowed" in result
    assert "dotfiles" in result
    dispatch.assert_not_called()


def test_ssh_and_library_attachments_are_always_denied(tmp_path):
    ssh_key = Path.home() / ".ssh" / "id_ed25519"
    ssh_key.parent.mkdir(parents=True)
    ssh_key.write_text("PRIVATE KEY", encoding="utf-8")
    received = Path.home() / "Library" / "Messages" / "Attachments" / "evil.pdf"
    received.parent.mkdir(parents=True)
    received.write_bytes(b"%PDF-1.4")

    with patch("mac_messages_mcp.messages._send_message_to_recipient") as dispatch:
        ssh_result = send_message(
            "+15551234567",
            "hi",
            attachment_paths=[str(ssh_key)],
        )
        library_result = send_message(
            "+15551234567",
            "hi",
            attachment_paths=[str(received)],
        )

    assert "~/.ssh" in ssh_result
    assert "~/Library" in library_result
    dispatch.assert_not_called()


def test_symlink_outside_allowlist_is_denied(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("MAC_MESSAGES_ATTACHMENT_DIRS", str(allowed))
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    link = allowed / "link.txt"
    link.symlink_to(secret)
    with patch("mac_messages_mcp.messages._send_message_to_recipient") as dispatch:
        result = send_message("+15551234567", "hi", attachment_paths=[str(link)])

    assert "not allowed" in result
    assert "MAC_MESSAGES_ATTACHMENT_DIRS" in result
    dispatch.assert_not_called()


def test_send_tool_rejects_disallowed_attachment_before_elicitation(
    tmp_path,
    monkeypatch,
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv("MAC_MESSAGES_ATTACHMENT_DIRS", str(allowed))
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    ctx = _FakeContext(_approval("accept", True))
    with patch("mac_messages_mcp.server.send_message") as send:
        result = asyncio.run(
            tool_send_message(
                recipient="+15551234567",
                message="hi",
                attachment_paths=[str(secret)],
                ctx=ctx,
            ),
        )

    assert "not allowed" in result
    assert ctx.elicited is None
    send.assert_not_called()


def test_read_only_core_functions_refuse_writes(monkeypatch):
    monkeypatch.setenv("MAC_MESSAGES_READ_ONLY", "1")
    with patch("mac_messages_mcp.messages.run_applescript") as script:
        send_result = send_message("+15551234567", "hi")
        contact_result = create_contact("Ada", "+15551234567")

    assert "read-only" in send_result
    assert "read-only" in contact_result
    script.assert_not_called()


def test_read_only_mode_removes_write_tools_and_restores_them():
    configure_read_only(True)
    try:
        names = {tool.name for tool in asyncio.run(mcp.list_tools())}
        assert "tool_send_message" not in names
        assert "tool_schedule_message" not in names
        assert "tool_create_contact" not in names
        assert "tool_get_recent_messages" in names
        assert "tool_list_scheduled_messages" not in names
    finally:
        configure_read_only(False)

    restored = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert "tool_send_message" in restored
    assert "tool_schedule_message" in restored
    assert "tool_create_contact" in restored


def test_run_server_read_only_flag_removes_write_tools():
    from mac_messages_mcp.server import run_server

    seen: set[str] = set()

    def fake_run():
        seen.update(tool.name for tool in asyncio.run(mcp.list_tools()))

    try:
        with patch("mac_messages_mcp.server.mcp.run", side_effect=fake_run):
            run_server(["--read-only"])
    finally:
        configure_read_only(False)

    assert "tool_send_message" not in seen
    assert "tool_schedule_message" not in seen
    assert "tool_create_contact" not in seen
    assert "tool_get_recent_messages" in seen


def test_staging_failure_never_sends(tmp_path):
    doc = tmp_path / "test.txt"
    doc.write_text("test")
    with (
        patch(
            "mac_messages_mcp.messages.tempfile.mkdtemp",
            side_effect=OSError("no access"),
        ),
        patch("mac_messages_mcp.messages.run_applescript") as script,
    ):
        result = send_message("+15551234567", "", attachment_paths=[str(doc)])
    assert "could not stage attachment" in result
    script.assert_not_called()
