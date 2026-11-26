from __future__ import annotations

from dataclasses import dataclass

from .db import Database
from .errors import AppError
from .history_retention import HISTORY_TABLES
from .services import ChatService
from .util.ids import new_id
from .util.time import utc_now


PREVIEW_PROMPT = (
    "引き継ぎ。現在の目的、継続すべき細かい指示・制約、決定事項と理由、"
    "進捗・残作業、必要なファイルや確認手順を、次のセッションへの指示としてまとめてください。"
    "自動実行に必要な前提も含め、秘密の値は含めないでください。"
    "引き継ぎの実行や設定変更はせず、確認用の要約だけを最終回答に出してください。"
)
MAX_SUMMARY_CHARS = 32_000
DELETE_TIMEOUT_ERROR = "Codex app-server request timed out: thread/delete"


def remove_deleted_handoff_archive(db: Database, run_id: str) -> None:
    db.execute(
        """DELETE FROM chats WHERE archived_at IS NOT NULL AND id IN (
               SELECT archive_chat_id FROM handoff_cleanup WHERE run_id=? AND action='delete'
           ) AND NOT EXISTS (
               SELECT 1 FROM handoff_cleanup WHERE run_id=? AND completed_at IS NULL
           )""",
        (run_id, run_id),
    )


@dataclass(frozen=True)
class Handoff:
    summary: str
    action: str

    @property
    def instruction(self) -> str:
        return (
            "以下は、このチャットで維持する利用者確認済みの引き継ぎ指示です。"
            "今は内容を受け取り、次の指示を待ってください。\n\n"
            + self.summary
        )


def latest_handoff_preview(chats: ChatService, chat_id: str) -> dict[str, str]:
    db = chats.db
    preview = db.fetchone(
        """SELECT run_id FROM messages
           WHERE chat_id=? AND role='user' AND kind='instruction'
           ORDER BY rowid DESC LIMIT 1""",
        (chat_id,),
    )
    if preview is not None:
        conclusion = db.fetchone(
            """SELECT m.content FROM messages m JOIN runs r ON r.id=m.run_id
               JOIN handoff_runs h ON h.run_id=r.id
               WHERE m.chat_id=? AND m.run_id=? AND m.kind='conclusion' AND r.status='succeeded' AND h.phase='preview'
               ORDER BY m.rowid DESC LIMIT 1""",
            (chat_id, preview["run_id"]),
        )
        if conclusion is not None:
            summary = conclusion["content"].strip()
            if 0 < len(summary) <= MAX_SUMMARY_CHARS:
                return {"runId": preview["run_id"], "summary": summary}
    raise AppError(
        "handoff_preview_required",
        "直前の引き継ぎ要約を確認できません。要約を作り直してください。",
        409,
    )


def confirmed_handoff(chats: ChatService, chat_id: str, preview_run_id: str, action: str) -> Handoff:
    preview = latest_handoff_preview(chats, chat_id)
    if preview["runId"] != preview_run_id:
        raise AppError("handoff_preview_changed", "引き継ぎ要約が更新されました。新しい要約を確認してください。", 409)
    return Handoff(preview["summary"], action)


def ensure_unshared_history(db: Database, chat_id: str, thread_id: str, *, active_only: bool) -> None:
    shared = db.fetchone(
        """SELECT 1 FROM chats WHERE id<>? AND (?=0 OR archived_at IS NULL) AND codex_session_id=?
           UNION ALL
           SELECT 1 FROM chat_provider_threads p JOIN chats c ON c.id=p.chat_id
           WHERE c.id<>? AND (?=0 OR c.archived_at IS NULL) AND p.thread_id=?
           LIMIT 1""",
        (chat_id, active_only, thread_id, chat_id, active_only, thread_id),
    )
    if shared:
        raise AppError("handoff_thread_shared", "別のチャットも同じ履歴を使用しています。", 409)


def switch_history(
    chats: ChatService, project_id: str, chat_id: str, run_id: str,
    provider: str, thread_id: str, handoff: Handoff,
) -> None:
    db = chats.db
    with db.transaction():
        chat = chats.get_chat_row(project_id, chat_id)
        if chat["archived_at"] is not None or not chat["can_continue"]:
            raise AppError("chat_read_only", "履歴を切り替えられないチャットです。", 409)
        old_threads = {
            (row["provider"], row["thread_id"])
            for row in chats.list_provider_threads(project_id, chat_id)
        }
        original = chat["codex_session_id"]
        if original and not any(old_id == original for _, old_id in old_threads):
            old_threads.add(("openai", original))
        if not old_threads or any(old_id == thread_id for _, old_id in old_threads):
            raise AppError("handoff_thread_invalid", "切り替える履歴を特定できませんでした。", 409)
        for _, old_id in old_threads:
            ensure_unshared_history(db, chat_id, old_id, active_only=handoff.action == "archive")
        archive_id = new_id("chat")
        now = utc_now()
        db.execute(
            """INSERT INTO chats(id, project_id, title, codex_session_id, transcript_path,
                                 created_at, updated_at, archived_at, can_continue)
               SELECT ?, project_id, title, codex_session_id, transcript_path,
                      created_at, updated_at, ?, 0 FROM chats WHERE id=?""",
            (archive_id, now, chat_id),
        )
        db.execute("UPDATE messages SET chat_id=? WHERE chat_id=? AND run_id IS NOT ?", (archive_id, chat_id, run_id))
        db.execute("UPDATE runs SET chat_id=? WHERE chat_id=? AND id<>?", (archive_id, chat_id, run_id))
        db.execute("UPDATE chat_provider_threads SET chat_id=? WHERE chat_id=?", (archive_id, chat_id))
        for table in HISTORY_TABLES:
            if table != "history_revision":
                db.execute(f"UPDATE {table} SET chat_id=? WHERE chat_id=?", (archive_id, chat_id))
        db.execute("DELETE FROM history_revision WHERE chat_id=?", (chat_id,))
        db.execute(
            """UPDATE chats SET codex_session_id=?, transcript_path=NULL, updated_at=?,
                      resume_on_start=0, resume_requested_at=NULL, resume_run_id=NULL WHERE id=?""",
            (thread_id, now, chat_id),
        )
        chats.upsert_provider_thread(project_id, chat_id, provider, thread_id, history_initialized=True)
        db.execute("DELETE FROM handoff_hidden_threads WHERE thread_id=?", (thread_id,))
        db.executemany("INSERT OR IGNORE INTO handoff_hidden_threads(thread_id) VALUES (?)",
                       [(old_id,) for _, old_id in sorted(old_threads)])
        db.executemany(
            "INSERT INTO handoff_cleanup(run_id, archive_chat_id, provider, thread_id, action) VALUES (?, ?, ?, ?, ?)",
            [(run_id, archive_id, old_provider, old_id, handoff.action) for old_provider, old_id in sorted(old_threads)],
        )
