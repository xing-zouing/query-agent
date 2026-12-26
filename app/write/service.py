"""写操作提案 → 确认执行。

安全约束：
- 只执行白名单动作，AI 不生成写 SQL；
- 必须 editor/admin 角色，且只能确认自己发起的提案；
- 确认时校验表版本，防止覆盖别人刚做的修改；
- 写操作持全局独占锁，读查询持共享锁；
- 写前递增表版本，写后失效相关缓存，并记录审计日志。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine
from starlette.concurrency import run_in_threadpool

from app.auth.service import AuthUser
from app.cache.semantic_cache import SemanticCache
from app.core.config import Settings
from app.core.exceptions import AppError, ConflictError
from app.core.limits import AsyncRWLock
from app.core.logging import get_logger, request_id_var
from app.db.versions import VersionManager
from app.write.actions import WriteAction, WriteRegistry

logger = get_logger(__name__)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


class WriteService:
    def __init__(
        self,
        *,
        business_engine: Engine,
        app_engine: Engine,
        registry: WriteRegistry,
        version_manager: VersionManager,
        cache: SemanticCache,
        rw_lock: AsyncRWLock,
        settings: Settings,
    ):
        self.business_engine = business_engine
        self.app_engine = app_engine
        self.registry = registry
        self.version_manager = version_manager
        self.cache = cache
        self.rw_lock = rw_lock
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return self.settings.write_enabled

    # ------------------------------------------------------------ propose
    async def propose(self, question: str, user: AuthUser) -> dict[str, Any]:
        self._require_editor(user)
        if not self.enabled:
            raise AppError("写操作当前未启用", status_code=403)
        selection = self.registry.rule_select(question)
        if not selection:
            raise AppError(
                "未识别到可执行的更新动作。支持：订单状态、产品价格、产品库存、客户等级。"
                "例如：把订单 SO20250100001 标记为已取消 / 把数据中台价格调整为 300000",
                status_code=400,
            )
        action = self.registry.get(selection.action)
        if not action:
            raise AppError("未知写操作", status_code=400)
        params = self.registry.validate_params(action, selection.params)
        target = await run_in_threadpool(self._resolve_target_sync, action, params)
        base_versions = await run_in_threadpool(
            self.version_manager.snapshot, list(action.tables)
        )
        preview = self.registry.preview_sql(action, params)
        target_label = self._target_label(action, params, target)
        warnings = self._warnings(action, question)
        scope_note = self._scope_note(action)
        now = time.time()
        proposal_id = f"wp_{uuid.uuid4().hex[:20]}"
        expires_at = now + self.settings.write_proposal_ttl_seconds
        with self.app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO write_proposals "
                    "(id, user_id, action_name, params_json, target_json, "
                    "base_versions_json, preview_sql, status, created_at, expires_at) "
                    "VALUES (:id, :uid, :action, :params, :target, :versions, "
                    ":preview, 'pending', :created, :expires)"
                ),
                {
                    "id": proposal_id,
                    "uid": user.username,
                    "action": action.name,
                    "params": _dump(params),
                    "target": _dump(target),
                    "versions": _dump(base_versions),
                    "preview": preview,
                    "created": now,
                    "expires": expires_at,
                },
            )
        logger.info(
            "write proposal created id=%s user=%s action=%s",
            proposal_id, user.username, action.name,
        )
        return {
            "id": proposal_id,
            "action": action.name,
            "title": action.title,
            "description": action.description,
            "params": params,
            "target": target,
            "target_table": action.target_table,
            "target_field": action.target_field,
            "target_label": target_label,
            "scope_note": scope_note,
            "warnings": warnings,
            "preview_sql": preview,
            "tables": list(action.tables),
            "status": "pending",
            "created_at": now,
            "expires_at": expires_at,
            "base_versions": base_versions,
        }

    # ------------------------------------------------------------ confirm
    async def confirm(self, proposal_id: str, user: AuthUser) -> dict[str, Any]:
        self._require_editor(user)
        proposal = await run_in_threadpool(self._load_proposal, proposal_id)
        self._check_proposal_access(proposal, user)
        if proposal["status"] != "pending":
            raise ConflictError(f"提案状态为 {proposal['status']}，不能执行")
        if float(proposal["expires_at"]) < time.time():
            await run_in_threadpool(
                self._mark_proposal, proposal_id, "expired", {"error": "proposal expired"}
            )
            raise AppError("提案已过期，请重新发起", status_code=410)

        if not self.enabled:
            raise AppError("写操作当前未启用", status_code=403)
        action = self.registry.get(proposal["action_name"])
        if not action:
            raise AppError("写操作动作不存在", status_code=400)

        result: dict[str, Any] | None = None
        versions: dict[str, int] = {}
        preview = ""

        async with self.rw_lock.write(timeout=self.settings.write_lock_timeout_seconds):
            # 在独占锁内重新读取，避免并发重复确认
            proposal = await run_in_threadpool(self._load_proposal, proposal_id)
            if proposal["status"] != "pending":
                raise ConflictError(f"提案状态为 {proposal['status']}，不能执行")
            self._check_proposal_access(proposal, user)
            if float(proposal["expires_at"]) < time.time():
                await run_in_threadpool(
                    self._mark_proposal, proposal_id, "expired", {"error": "proposal expired"}
                )
                raise AppError("提案已过期，请重新发起", status_code=410)

            params = self.registry.validate_params(action, proposal["params"])
            preview = self.registry.preview_sql(action, params)

            # 行级乐观冲突检查：允许并发修改不同产品/订单，只有目标行变化才失效
            expected_target = proposal.get("target") or {}
            if expected_target:
                current_target = await run_in_threadpool(
                    self._resolve_target_sync, action, params
                )
                if not self._target_matches(action, expected_target, current_target):
                    await run_in_threadpool(
                        self._mark_proposal,
                        proposal_id,
                        "stale",
                        {"error": "target row changed"},
                    )
                    raise ConflictError(
                        "目标数据已被其他人修改，提案已失效，请重新发起"
                    )
            else:
                # 兼容旧提案：没有目标快照时退回表版本检查
                current_versions = await run_in_threadpool(
                    self.version_manager.snapshot, list(action.tables)
                )
                if current_versions != proposal["base_versions"]:
                    await run_in_threadpool(
                        self._mark_proposal,
                        proposal_id,
                        "stale",
                        {"error": "base versions changed"},
                    )
                    raise ConflictError(
                        "目标数据已被其他人修改，提案已失效，请重新发起"
                    )
            # 先递增版本，确保即使写事务随后失败，相关缓存也不会继续复用
            versions = await run_in_threadpool(
                self.version_manager.bump,
                list(action.tables),
                f"write:{action.name}",
            )
            try:
                result = await run_in_threadpool(
                    self._execute_action_sync, action, params
                )
            except Exception as exc:
                message = exc.message if isinstance(exc, AppError) else str(exc)
                try:
                    await run_in_threadpool(
                        self._mark_proposal, proposal_id, "failed", {"error": message}
                    )
                    await run_in_threadpool(
                        self._audit,
                        user, action, params, preview,
                        {"error": message, "table_versions": versions},
                        versions, "failed", message,
                    )
                except Exception as audit_exc:  # pragma: no cover
                    logger.warning("记录写失败审计时出错: %s", audit_exc)
                logger.warning("write failed proposal=%s: %s", proposal_id, message)
                if isinstance(exc, AppError):
                    raise
                raise AppError(f"写操作失败: {message}", status_code=422) from exc

            result.update(
                {
                    "proposal_id": proposal_id,
                    "action": action.name,
                    "title": action.title,
                    "params": params,
                    "target_table": action.target_table,
                    "target_field": action.target_field,
                    "target_label": self._target_label(
                        action, params, result.get("before") or {}
                    ),
                    "scope_note": self._scope_note(action),
                    "preview_sql": preview,
                    "table_versions": versions,
                    "status": "success",
                }
            )
            try:
                await run_in_threadpool(
                    self._mark_proposal, proposal_id, "executed", result
                )
            except Exception as exc:  # pragma: no cover
                logger.warning("更新写提案状态失败: %s", exc)

        # 写锁已释放：缓存清理与审计不再阻塞读请求。
        # 表版本已经在锁内递增，即使这里失败，旧缓存也无法继续命中。
        if result is not None:
            try:
                await run_in_threadpool(self.cache.invalidate_tables, list(action.tables))
            except Exception as exc:  # pragma: no cover
                logger.warning("写后缓存失效失败（表版本仍会阻止复用）: %s", exc)
            try:
                await run_in_threadpool(
                    self._audit,
                    user, action, params, preview, result, versions, "success", None,
                )
            except Exception as exc:  # pragma: no cover
                logger.warning("写成功但审计落库失败: %s", exc)
            logger.info(
                "write executed proposal=%s user=%s action=%s affected=%s",
                proposal_id, user.username, action.name,
                result.get("affected_rows"),
            )
        return result

    def cleanup_proposals(self, older_than_days: int = 7) -> int:
        """清理失败的旧提案；已执行提案保留供审计。"""
        cutoff = time.time() - max(1, older_than_days) * 86400
        with self.app_engine.begin() as conn:
            result = conn.execute(
                text(
                    "DELETE FROM write_proposals WHERE status IN "
                    "('pending','expired','stale','rejected','failed') "
                    "AND created_at < :cutoff"
                ),
                {"cutoff": cutoff},
            )
            deleted = int(result.rowcount or 0)
        if deleted:
            logger.info("cleaned up %d old write proposals", deleted)
        return deleted

    async def reject(self, proposal_id: str, user: AuthUser) -> dict[str, Any]:
        self._require_editor(user)
        proposal = await run_in_threadpool(self._load_proposal, proposal_id)
        self._check_proposal_access(proposal, user)
        if proposal["status"] != "pending":
            raise ConflictError(f"提案状态为 {proposal['status']}，不能取消")
        await run_in_threadpool(
            self._mark_proposal, proposal_id, "rejected", {"message": "rejected by user"}
        )
        return {"proposal_id": proposal_id, "status": "rejected"}

    def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.app_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, ts, request_id, user_id, action_name, params_json, "
                    "sql_preview, affected_rows, before_json, after_json, "
                    "table_versions_json, status, error_text "
                    "FROM write_audit ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": max(1, min(limit, 100))},
            ).mappings().all()
        out = []
        for row in rows:
            item = dict(row)
            for key in ("params_json", "before_json", "after_json", "table_versions_json"):
                try:
                    item[key] = json.loads(item.get(key) or "{}")
                except Exception:
                    pass
            out.append(item)
        return out

    # ------------------------------------------------------------ internals
    @staticmethod
    def _target_matches(
        action: WriteAction, expected: dict[str, Any], current: dict[str, Any]
    ) -> bool:
        if not expected or not current:
            return False
        try:
            if int(expected.get("id", -1)) != int(current.get("id", -2)):
                return False
        except (TypeError, ValueError):
            return False
        if action.name == "update_order_status":
            return expected.get("status") == current.get("status")
        if action.name == "update_product_price":
            try:
                return float(expected.get("unit_price")) == float(current.get("unit_price"))
            except (TypeError, ValueError):
                return False
        if action.name == "update_product_stock":
            try:
                return int(expected.get("stock") or 0) == int(current.get("stock") or 0)
            except (TypeError, ValueError):
                return False
        if action.name == "update_customer_level":
            return expected.get("level") == current.get("level")
        return False

    @staticmethod
    def _target_label(
        action: WriteAction, params: dict[str, Any], target: dict[str, Any]
    ) -> str:
        if action.name == "update_order_status":
            return f"订单 {params.get('order_no', '')}"
        if action.name in ("update_product_price", "update_product_stock"):
            target_id = target.get("id")
            suffix = f"（id={target_id}）" if target_id is not None else ""
            return f"产品 {params.get('product_name', '')}{suffix}"
        if action.name == "update_customer_level":
            target_id = target.get("id")
            suffix = f"（id={target_id}）" if target_id is not None else ""
            return f"客户 {params.get('customer_name', '')}{suffix}"
        return action.title

    @staticmethod
    def _scope_note(action: WriteAction) -> str:
        if action.name == "update_product_price":
            return (
                "修改 products.unit_price（产品主数据）；"
                "order_items.unit_price 中保存的历史成交价不会改变。"
            )
        if action.name == "update_product_stock":
            return "修改 products.stock（产品主数据）。"
        if action.name == "update_order_status":
            return "修改 orders.status（订单主表）。"
        if action.name == "update_customer_level":
            return "修改 customers.level（客户主数据）。"
        return ""

    @staticmethod
    def _warnings(action: WriteAction, question: str) -> list[str]:
        warnings: list[str] = []
        if action.name in ("update_product_price", "update_product_stock") and re.search(
            r"SO\d{6,}", question or "", re.I
        ):
            warnings.append(
                "检测到订单号，但当前动作修改的是产品主数据 "
                f"{action.target_table}.{action.target_field}，不会修改该订单的成交价"
                "（订单明细在 order_items.unit_price）。如果只想修改这一笔订单，"
                "当前白名单暂不包含订单明细改价动作，请先取消。"
            )
        return warnings

    def _load_proposal(self, proposal_id: str) -> dict[str, Any]:
        with self.app_engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM write_proposals WHERE id = :id"),
                {"id": proposal_id},
            ).mappings().first()
        if not row:
            raise AppError("写操作提案不存在", status_code=404)
        item = dict(row)
        for key in ("params_json", "target_json", "base_versions_json", "result_json"):
            raw = item.get(key)
            if raw:
                try:
                    item[key] = json.loads(raw)
                except Exception:
                    item[key] = {}
            elif key == "result_json":
                item[key] = None
        item["base_versions"] = item.pop("base_versions_json", {})
        item["target"] = item.pop("target_json", {})
        item["params"] = item.pop("params_json", {})
        item["result"] = item.pop("result_json", None)
        return item

    @staticmethod
    def _check_proposal_access(proposal: dict[str, Any], user: AuthUser) -> None:
        if proposal["user_id"] != user.username and not user.is_admin:
            raise AppError("只能操作自己发起的写提案", status_code=403)

    @staticmethod
    def _require_editor(user: AuthUser | None) -> None:
        if not user:
            raise AppError("请先登录公司内部账号", status_code=401)
        if not user.is_editor:
            raise AppError("当前账号只有查询权限，不能修改数据库", status_code=403)

    def _mark_proposal(self, proposal_id: str, status: str, result: Any) -> None:
        with self.app_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE write_proposals SET status = :status, executed_at = :ts, "
                    "result_json = :result WHERE id = :id"
                ),
                {
                    "status": status,
                    "ts": time.time(),
                    "result": _dump(result),
                    "id": proposal_id,
                },
            )

    def _audit(
        self,
        user: AuthUser,
        action: WriteAction,
        params: dict[str, Any],
        preview: str,
        result: dict[str, Any],
        versions: dict[str, int],
        status: str,
        error: str | None,
    ) -> None:
        before = _dump(result.get("before")) if "before" in result else None
        after = _dump(result.get("after")) if "after" in result else None
        with self.app_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO write_audit "
                    "(ts, request_id, user_id, action_name, params_json, sql_preview, "
                    "affected_rows, before_json, after_json, table_versions_json, "
                    "status, error_text) "
                    "VALUES (:ts, :rid, :uid, :action, :params, :preview, :affected, "
                    ":before, :after, :versions, :status, :error)"
                ),
                {
                    "ts": time.time(),
                    "rid": request_id_var.get(),
                    "uid": user.username,
                    "action": action.name,
                    "params": _dump(params),
                    "preview": preview,
                    "affected": int(result.get("affected_rows") or 0),
                    "before": before or "{}",
                    "after": after or "{}",
                    "versions": _dump(versions),
                    "status": status,
                    "error": error,
                },
            )

    def _lock_clause(self) -> str:
        return " FOR UPDATE" if self.business_engine.dialect.name == "mysql" else ""

    def _resolve_target_sync(
        self,
        action: WriteAction,
        params: dict[str, Any],
        conn=None,
        lock: bool = False,
    ) -> dict[str, Any]:
        def run(connection) -> dict[str, Any]:
            lock_sql = self._lock_clause() if lock else ""
            if action.name == "update_order_status":
                row = connection.execute(
                    text(
                        "SELECT id, order_no, status, order_date FROM orders "
                        f"WHERE order_no = :order_no{lock_sql}"
                    ),
                    {"order_no": params["order_no"]},
                ).mappings().first()
                if not row:
                    raise AppError("订单不存在", status_code=404)
                return {k: _json_safe(v) for k, v in dict(row).items()}
            if action.name in ("update_product_price", "update_product_stock"):
                rows = connection.execute(
                    text(
                        "SELECT id, name, unit_price, stock, status FROM products "
                        f"WHERE name = :name LIMIT 2{lock_sql}"
                    ),
                    {"name": params["product_name"]},
                ).mappings().all()
                if not rows:
                    raise AppError("产品不存在", status_code=404)
                if len(rows) > 1:
                    raise ConflictError("匹配到多个同名产品，请补充更精确的名称")
                return {k: _json_safe(v) for k, v in dict(rows[0]).items()}
            if action.name == "update_customer_level":
                rows = connection.execute(
                    text(
                        "SELECT id, name, level FROM customers "
                        f"WHERE name = :name LIMIT 2{lock_sql}"
                    ),
                    {"name": params["customer_name"]},
                ).mappings().all()
                if not rows:
                    raise AppError("客户不存在", status_code=404)
                if len(rows) > 1:
                    raise ConflictError("匹配到多个同名客户，请补充更精确的名称")
                return {k: _json_safe(v) for k, v in dict(rows[0]).items()}
            raise AppError("不支持的写操作", status_code=400)

        if conn is not None:
            return run(conn)
        with self.business_engine.connect() as connection:
            return run(connection)

    def _execute_action_sync(
        self, action: WriteAction, params: dict[str, Any]
    ) -> dict[str, Any]:
        with self.business_engine.begin() as conn:
            target = self._resolve_target_sync(action, params, conn=conn, lock=True)
            affected = 0
            message = ""

            if action.name == "update_order_status":
                if target["status"] == params["status"]:
                    message = "订单状态未变化"
                else:
                    result = conn.execute(
                        text("UPDATE orders SET status = :status WHERE id = :id"),
                        {"status": params["status"], "id": target["id"]},
                    )
                    affected = int(result.rowcount or 0)
            elif action.name == "update_product_price":
                if float(target["unit_price"]) == float(params["price"]):
                    message = "产品价格未变化"
                else:
                    result = conn.execute(
                        text("UPDATE products SET unit_price = :price WHERE id = :id"),
                        {"price": params["price"], "id": target["id"]},
                    )
                    affected = int(result.rowcount or 0)
            elif action.name == "update_product_stock":
                current = int(target["stock"] or 0)
                mode = params.get("mode", "set")
                quantity = int(params["quantity"])
                new_stock = (
                    quantity if mode == "set"
                    else current + quantity if mode == "increase"
                    else current - quantity
                )
                if new_stock < 0:
                    raise AppError("库存不能为负数", status_code=422)
                if new_stock == current:
                    message = "库存未变化"
                else:
                    result = conn.execute(
                        text("UPDATE products SET stock = :stock WHERE id = :id"),
                        {"stock": new_stock, "id": target["id"]},
                    )
                    affected = int(result.rowcount or 0)
            elif action.name == "update_customer_level":
                if target["level"] == params["level"]:
                    message = "客户等级未变化"
                else:
                    result = conn.execute(
                        text("UPDATE customers SET level = :level WHERE id = :id"),
                        {"level": params["level"], "id": target["id"]},
                    )
                    affected = int(result.rowcount or 0)
            else:
                raise AppError("不支持的写操作", status_code=400)

            after = self._resolve_target_sync(action, params, conn=conn, lock=False)
            return {
                "before": target,
                "after": after,
                "affected_rows": affected,
                "message": message,
            }
