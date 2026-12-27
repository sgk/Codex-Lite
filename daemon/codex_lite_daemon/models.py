from __future__ import annotations

import json

def project_out(row: dict) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "path": row["path"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def chat_out(row: dict) -> dict:
    return {
        "id": row["id"],
        "projectId": row["project_id"],
        "title": _display_title(row["title"]),
        "codexSessionId": row["codex_session_id"],
        "parentThreadId": row.get("visible_parent_thread_id", row.get("parent_thread_id")),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "canContinue": bool(row.get("can_continue", 1)),
        "continueDisabledReason": row.get("continue_disabled_reason"),
        "hasAutomation": bool(row.get("has_automation", 0)),
        "hasEnabledAutomation": bool(row.get("has_enabled_automation", 0)),
    }


def message_out(row: dict) -> dict:
    result = {
        "id": row["id"],
        "chatId": row["chat_id"],
        "role": row["role"],
        "content": row["content"],
        "runId": row["run_id"],
        "createdAt": row["created_at"],
        "kind": row["kind"],
    }
    raw = row.get("attachments_json")
    if raw:
        attachments = json.loads(raw)
        if attachments:
            result["attachments"] = attachments
    return result


def automation_out(row: dict) -> dict:
    return {
        "id": row["id"],
        "projectId": row["project_id"],
        "chatId": row["chat_id"],
        "name": row["name"],
        "prompt": row["prompt"],
        "scheduleKind": row["schedule_kind"],
        "executionEnvironment": row.get("execution_environment", "chat"),
        "intervalMinutes": row["interval_minutes"],
        "weekdays": [day for day in range(1, 8) if row["weekday_mask"] & (1 << (day - 1))],
        "startMinute": row["start_minute"],
        "endMinute": row["end_minute"],
        "enabled": bool(row["enabled"]),
        "running": bool(row.get("running", 0)),
        "nextRunAt": row.get("next_run_at"),
        "lastRunAt": row.get("last_run_at"),
        "lastError": row.get("last_error"),
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def run_out(row: dict) -> dict:
    return {
        "id": row["id"],
        "chatId": row["chat_id"],
        "status": row["status"],
        "pid": row["pid"],
        "exitCode": row["exit_code"],
        "startedAt": row["started_at"],
        "finishedAt": row["finished_at"],
        "logPath": row["log_path"],
        "error": row["error"],
    }


def _display_title(value: str | None) -> str:
    text = " ".join((value or "").split())
    if not text:
        return "New Chat"
    if len(text) > 80:
        return text[:77].rstrip() + "..."
    return text
