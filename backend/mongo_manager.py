"""MongoDB-backed DatabaseManager for cloud/Render deployments.

Local/desktop mode continues to use SQLite via :class:`db_manager.DatabaseManager`.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument

try:
    from utils.encryption import decrypt_data, encrypt_data
except ModuleNotFoundError:
    from config.utils.encryption import decrypt_data, encrypt_data


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class MongoDatabaseManager:
    """Drop-in MongoDB replacement for :class:`db_manager.DatabaseManager`."""

    def __init__(self, uri: str, db_name: str | None = None):
        self.uri = uri
        self.client = MongoClient(uri)
        if db_name:
            self.db = self.client[db_name]
        else:
            default_db = self.client.get_default_database()
            self.db = default_db if default_db is not None else self.client["linkdapply"]

        self._ensure_indexes()

    def _ensure_indexes(self) -> None:
        self.db.configs.create_index([("user_id", ASCENDING), ("key", ASCENDING)], unique=True)
        self.db.subscriptions.create_index([("user_id", ASCENDING)], unique=True)
        self.db.user_sessions.create_index([("user_id", ASCENDING)], unique=True)
        self.db.assets.create_index([("key", ASCENDING)], unique=True)
        self.db.automation_tasks.create_index([("id", ASCENDING)], unique=True)
        self.db.bot_runs.create_index([("id", ASCENDING)], unique=True)
        self.db.resumes.create_index([("id", ASCENDING)], unique=True)
        self.db.applications.create_index([("user_id", ASCENDING), ("applied_at", DESCENDING)])
        self.db.community_posts.create_index([("id", ASCENDING)], unique=True)
        self.db.community_replies.create_index([("id", ASCENDING)], unique=True)
        self.db.community_replies.create_index([("post_id", ASCENDING), ("created_at", ASCENDING)])
        self.db.feedback.create_index([("id", ASCENDING)], unique=True)

    def _next_id(self, name: str) -> int:
        doc = self.db.counters.find_one_and_update(
            {"_id": name},
            {"$inc": {"seq": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc["seq"])

    # --- Configs ---
    def set_config(self, key, value, category, *, user_id: str):
        is_secret = category in ["secrets", "credentials"]
        val_str = json.dumps(value) if not isinstance(value, str) else value
        if is_secret and val_str:
            val_str = encrypt_data(val_str)

        self.db.configs.update_one(
            {"user_id": user_id, "key": key},
            {
                "$set": {
                    "user_id": user_id,
                    "key": key,
                    "value": val_str,
                    "category": category,
                    "is_secret": bool(is_secret),
                    "updated_at": _utcnow(),
                }
            },
            upsert=True,
        )

    def delete_config(self, key, category=None, *, user_id: str):
        query: dict[str, Any] = {"user_id": user_id, "key": key}
        if category:
            query["category"] = category
        res = self.db.configs.delete_one(query)
        return res.deleted_count > 0

    @staticmethod
    def _decode_config(doc: dict[str, Any]):
        val = doc.get("value")
        if doc.get("is_secret") and val:
            decrypted = decrypt_data(val)
            if decrypted is not None:
                val = decrypted
        try:
            return json.loads(val)
        except Exception:
            return val

    def get_config(self, key, default=None, *, user_id: str):
        doc = self.db.configs.find_one({"user_id": user_id, "key": key})
        if not doc:
            return default
        return self._decode_config(doc)

    def get_all_by_category(self, category, *, user_id: str):
        cursor = self.db.configs.find({"user_id": user_id, "category": category})
        return {doc["key"]: self._decode_config(doc) for doc in cursor}

    def list_config_user_ids(self, category: str, key: str) -> list[str]:
        cursor = self.db.configs.find({"category": category, "key": key}, {"user_id": 1})
        return sorted({doc["user_id"] for doc in cursor if doc.get("user_id")})

    # --- Subscriptions ---
    def upsert_subscription(self, user_id, **kwargs):
        now = _utcnow()
        update_fields = {**kwargs, "user_id": user_id, "updated_at": now}
        self.db.subscriptions.update_one(
            {"user_id": user_id},
            {"$set": update_fields, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )

    def get_user_subscription(self, user_id):
        doc = self.db.subscriptions.find_one({"user_id": user_id}, {"_id": 0})
        return doc

    # --- Bot Runs ---
    def start_bot_run(self, user_id):
        run_id = self._next_id("bot_runs")
        self.db.bot_runs.insert_one(
            {
                "id": run_id,
                "user_id": user_id,
                "status": "running",
                "started_at": _utcnow(),
                "ended_at": None,
                "applications_count": 0,
            }
        )
        return run_id

    def end_bot_run(self, run_id, count=0):
        self.db.bot_runs.update_one(
            {"id": run_id},
            {"$set": {"status": "completed", "ended_at": _utcnow(), "applications_count": count}},
        )

    def get_recent_bot_runs(self, limit=10, user_id=None):
        query = {"user_id": user_id} if user_id is not None else {}
        return list(
            self.db.bot_runs.find(query, {"_id": 0})
            .sort("started_at", DESCENDING)
            .limit(limit)
        )

    # --- Applications ---
    def log_application(self, user_id, **kwargs):
        doc = {
            "id": self._next_id("applications"),
            "user_id": user_id,
            "applied_at": kwargs.pop("applied_at", _utcnow()),
            **kwargs,
        }
        self.db.applications.insert_one(doc)

    def get_monthly_application_count(self, user_id):
        now = _utcnow()
        start_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return self.db.applications.count_documents(
            {"user_id": user_id, "applied_at": {"$gte": start_of_month}}
        )

    def get_application_stats(self, user_id):
        total = self.db.applications.count_documents({"user_id": user_id})
        success = self.db.applications.count_documents({"user_id": user_id, "status": "Success"})
        failed = self.db.applications.count_documents({"user_id": user_id, "status": "Failed"})
        skipped = self.db.applications.count_documents({"user_id": user_id, "status": "Skipped"})
        return {
            "total": total,
            "success": success,
            "failed": failed,
            "skipped": skipped,
        }

    def get_recent_applications(self, user_id, limit=20):
        return list(
            self.db.applications.find({"user_id": user_id}, {"_id": 0})
            .sort("applied_at", DESCENDING)
            .limit(limit)
        )

    def get_last_activity_snapshot(self, user_id: str):
        apps = list(
            self.db.applications.find({"user_id": user_id}, {"_id": 0})
            .sort("applied_at", DESCENDING)
            .limit(20)
        )
        latest_success = next((a for a in apps if a.get("status") == "Success"), None)
        latest_failed = next((a for a in apps if a.get("status") == "Failed"), None)
        latest_any = apps[0] if apps else None

        def pack(app):
            if not app:
                return None
            applied_at = app.get("applied_at")
            return {
                "job_title": app.get("job_title"),
                "company": app.get("company"),
                "status": app.get("status"),
                "job_url": app.get("job_url"),
                "applied_at": applied_at.isoformat() if isinstance(applied_at, datetime) else applied_at,
                "reason": app.get("reason"),
            }

        return {
            "latest": pack(latest_any),
            "last_success": pack(latest_success),
            "last_failed": pack(latest_failed),
        }

    # --- User Sessions ---
    def set_user_session(self, user_id, cookies_dict):
        encrypted_cookies = encrypt_data(json.dumps(cookies_dict))
        self.db.user_sessions.update_one(
            {"user_id": user_id},
            {"$set": {"user_id": user_id, "cookies_json": encrypted_cookies, "updated_at": _utcnow()}},
            upsert=True,
        )

    def get_user_session(self, user_id):
        doc = self.db.user_sessions.find_one({"user_id": user_id})
        if doc and doc.get("cookies_json"):
            decrypted = decrypt_data(doc["cookies_json"])
            if decrypted:
                return json.loads(decrypted)
        return None

    # --- Resumes ---
    def upsert_resume_metadata(self, user_id, file_name, storage_path, is_default=False):
        if is_default:
            self.db.resumes.update_many({"user_id": user_id}, {"$set": {"is_default": False}})
        now = _utcnow()
        existing = self.db.resumes.find_one({"user_id": user_id, "storage_path": storage_path})
        if existing:
            self.db.resumes.update_one(
                {"id": existing["id"]},
                {"$set": {"file_name": file_name, "is_default": bool(is_default), "uploaded_at": now}},
            )
            return existing["id"]

        resume_id = self._next_id("resumes")
        self.db.resumes.insert_one(
            {
                "id": resume_id,
                "user_id": user_id,
                "file_name": file_name,
                "storage_path": storage_path,
                "is_default": bool(is_default),
                "uploaded_at": now,
            }
        )
        return resume_id

    def get_user_resumes(self, user_id):
        return list(
            self.db.resumes.find({"user_id": user_id}, {"_id": 0}).sort("uploaded_at", DESCENDING)
        )

    def set_default_resume(self, user_id, resume_id):
        self.db.resumes.update_many({"user_id": user_id}, {"$set": {"is_default": False}})
        self.db.resumes.update_one(
            {"id": resume_id, "user_id": user_id},
            {"$set": {"is_default": True}},
        )

    # --- Assets ---
    def set_asset(self, key, filename, content, category):
        self.db.assets.update_one(
            {"key": key},
            {
                "$set": {
                    "key": key,
                    "filename": filename,
                    "content": content,
                    "category": category,
                    "updated_at": _utcnow(),
                }
            },
            upsert=True,
        )

    def get_asset(self, key):
        return self.db.assets.find_one({"key": key}, {"_id": 0})

    # --- Automation Tasks ---
    def reconcile_stale_automation_tasks(self, max_age_minutes: int | None = None) -> int:
        if max_age_minutes is None:
            raw = os.getenv("AUTOMATION_STALE_MINUTES", "45")
            try:
                max_age_minutes = max(1, int(raw))
            except ValueError:
                max_age_minutes = 45
        now = _utcnow()
        cutoff = now - timedelta(minutes=max_age_minutes)
        res = self.db.automation_tasks.update_many(
            {"status": "running", "started_at": {"$lt": cutoff}},
            {"$set": {"status": "failed", "ended_at": now, "exit_code": -1}},
        )
        return int(res.modified_count)

    def create_automation_task(self, task_id, user_id, action, params=None, log_file=None):
        self.db.automation_tasks.insert_one(
            {
                "id": task_id,
                "user_id": user_id,
                "action": action,
                "status": "running",
                "params": json.dumps(params or {}),
                "log_file": log_file,
                "started_at": _utcnow(),
                "ended_at": None,
                "exit_code": None,
            }
        )

    def finalize_automation_task(self, task_id, exit_code, status=None):
        final_status = status or ("completed" if exit_code == 0 else "failed")
        self.db.automation_tasks.update_one(
            {"id": task_id},
            {"$set": {"exit_code": exit_code, "status": final_status, "ended_at": _utcnow()}},
        )

    def get_automation_task(self, task_id):
        doc = self.db.automation_tasks.find_one({"id": task_id}, {"_id": 0})
        return self._automation_task_to_dict(doc) if doc else None

    def list_automation_tasks(self, limit=50, user_id=None):
        query = {"user_id": user_id} if user_id is not None else {}
        docs = (
            self.db.automation_tasks.find(query, {"_id": 0})
            .sort("started_at", DESCENDING)
            .limit(limit)
        )
        return [self._automation_task_to_dict(d) for d in docs]

    def count_automation_tasks_today(self, user_id):
        start = _utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        return self.db.automation_tasks.count_documents(
            {"user_id": user_id, "started_at": {"$gte": start}}
        )

    def get_automation_task_stats(self, user_id=None):
        query = {"user_id": user_id} if user_id is not None else {}
        docs = list(self.db.automation_tasks.find(query, {"_id": 0}))
        total = len(docs)
        running = sum(1 for d in docs if d.get("status") == "running")
        completed = sum(1 for d in docs if d.get("status") == "completed")
        failed = sum(1 for d in docs if d.get("status") == "failed")
        cancelled = sum(1 for d in docs if d.get("status") == "cancelled")
        by_action: dict[str, int] = {}
        for d in docs:
            act = d.get("action") or "unknown"
            by_action[act] = by_action.get(act, 0) + 1
        return {
            "total": total,
            "running": running,
            "completed": completed,
            "failed": failed,
            "cancelled": cancelled,
            "by_action": by_action,
        }

    @staticmethod
    def _automation_task_to_dict(doc: dict[str, Any]) -> dict[str, Any]:
        started_at = doc.get("started_at")
        ended_at = doc.get("ended_at")
        return {
            "id": doc.get("id"),
            "user_id": doc.get("user_id"),
            "action": doc.get("action"),
            "status": doc.get("status"),
            "params": json.loads(doc["params"]) if doc.get("params") else {},
            "log_file": doc.get("log_file"),
            "started_at": started_at.isoformat() if isinstance(started_at, datetime) else started_at,
            "ended_at": ended_at.isoformat() if isinstance(ended_at, datetime) else ended_at,
            "exit_code": doc.get("exit_code"),
        }

    # --- Feedback ---
    def create_feedback(
        self,
        *,
        user_id: str | None,
        user_email: str | None,
        user_name: str | None,
        category: str,
        message: str,
        page_url: str | None = None,
    ) -> dict[str, Any]:
        fb_id = self._next_id("feedback")
        now = _utcnow()
        self.db.feedback.insert_one(
            {
                "id": fb_id,
                "user_id": user_id,
                "user_email": user_email,
                "user_name": user_name,
                "category": category,
                "message": message,
                "page_url": page_url,
                "created_at": now,
            }
        )
        return {
            "id": fb_id,
            "category": category,
            "created_at": now.isoformat(),
        }

    # --- Community ---
    def ensure_community_seeded(self) -> None:
        if self.db.community_posts.count_documents({}) > 0:
            return
        now = _utcnow()
        post1_id = self._next_id("community_posts")
        self.db.community_posts.insert_one(
            {
                "id": post1_id,
                "user_id": "seed:team",
                "author_name": "LinkdApply Team",
                "category": "Tip",
                "title": "Start with 10-15 daily applications before scaling up",
                "body": (
                    "Warming up a LinkedIn session with a small daily cap keeps "
                    "your account healthy and lets you review the first batch of "
                    "answers before running larger queues."
                ),
                "created_at": now - timedelta(days=2),
            }
        )
        self.db.community_replies.insert_one(
            {
                "id": self._next_id("community_replies"),
                "post_id": post1_id,
                "user_id": "seed:member",
                "author_name": "Early Adopter",
                "body": "Confirmed — keeping follow-up questions tailored in Setup made a big difference.",
                "created_at": now - timedelta(days=1, hours=20),
            }
        )
        self.db.community_posts.insert_one(
            {
                "id": self._next_id("community_posts"),
                "user_id": "seed:team",
                "author_name": "LinkdApply Team",
                "category": "Showcase",
                "title": "Share what job filters or AI prompts are working for you",
                "body": (
                    "Drop your favourite search keywords, location settings, or "
                    "outreach angles below so others can learn from real setups."
                ),
                "created_at": now - timedelta(days=1),
            }
        )

    @staticmethod
    def _community_reply_to_dict(doc: dict[str, Any]) -> dict[str, Any]:
        created_at = doc.get("created_at")
        return {
            "id": doc["id"],
            "post_id": doc["post_id"],
            "author_name": doc["author_name"],
            "body": doc["body"],
            "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
        }

    @staticmethod
    def _community_post_to_dict(doc: dict[str, Any], replies: list[dict]) -> dict[str, Any]:
        created_at = doc.get("created_at")
        return {
            "id": doc["id"],
            "author_name": doc["author_name"],
            "category": doc["category"],
            "title": doc["title"],
            "body": doc["body"],
            "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
            "replies": replies,
        }

    def list_community_posts(self, *, limit: int = 50) -> list[dict]:
        self.ensure_community_seeded()
        posts = list(
            self.db.community_posts.find({}, {"_id": 0})
            .sort([("created_at", DESCENDING), ("id", DESCENDING)])
            .limit(limit)
        )
        post_ids = [p["id"] for p in posts]
        replies_by_post: dict[int, list[dict]] = {pid: [] for pid in post_ids}
        if post_ids:
            replies = self.db.community_replies.find(
                {"post_id": {"$in": post_ids}}, {"_id": 0}
            ).sort([("created_at", ASCENDING), ("id", ASCENDING)])
            for r in replies:
                replies_by_post.setdefault(r["post_id"], []).append(
                    self._community_reply_to_dict(r)
                )
        return [
            self._community_post_to_dict(p, replies_by_post.get(p["id"], []))
            for p in posts
        ]

    def get_community_post(self, post_id: int) -> dict | None:
        post = self.db.community_posts.find_one({"id": post_id}, {"_id": 0})
        if not post:
            return None
        replies = [
            self._community_reply_to_dict(r)
            for r in self.db.community_replies.find({"post_id": post_id}, {"_id": 0}).sort(
                [("created_at", ASCENDING), ("id", ASCENDING)]
            )
        ]
        return self._community_post_to_dict(post, replies)

    def create_community_post(
        self,
        *,
        user_id: str,
        author_name: str,
        category: str,
        title: str,
        body: str,
    ) -> dict[str, Any]:
        post_id = self._next_id("community_posts")
        doc = {
            "id": post_id,
            "user_id": user_id,
            "author_name": author_name,
            "category": category,
            "title": title,
            "body": body,
            "created_at": _utcnow(),
        }
        self.db.community_posts.insert_one(doc)
        return self._community_post_to_dict(doc, [])

    def create_community_reply(
        self,
        *,
        post_id: int,
        user_id: str,
        author_name: str,
        body: str,
    ) -> dict | None:
        if not self.db.community_posts.find_one({"id": post_id}):
            return None
        reply_id = self._next_id("community_replies")
        doc = {
            "id": reply_id,
            "post_id": post_id,
            "user_id": user_id,
            "author_name": author_name,
            "body": body,
            "created_at": _utcnow(),
        }
        self.db.community_replies.insert_one(doc)
        return self._community_reply_to_dict(doc)

    def close(self):
        self.client.close()
