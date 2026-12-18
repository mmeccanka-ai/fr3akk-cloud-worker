"""Zero-dependency async HTTP health-check and read-only status dashboard for 24/7 cloud hosting."""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

logger = logging.getLogger("KosellBot.Web")


class StatusWebServer:
    """Serves /health (JSON) and / (HTML dashboard) so cloud PaaS keeps the bot alive 24/7."""

    def __init__(
        self,
        host: str,
        port: int,
        status_provider: Callable[[], dict[str, Any]],
        *,
        hide_public_stats: bool | None = None,
        dashboard_key: str | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self._status_provider = status_provider
        if hide_public_stats is None:
            env_hide = os.environ.get("HIDE_PUBLIC_STATS", "").strip().lower()
            if env_hide in ("1", "true", "yes"):
                hide_public_stats = True
            elif env_hide in ("0", "false", "no"):
                hide_public_stats = False
            else:
                hide_public_stats = bool(os.environ.get("SPACE_ID"))
        self.hide_public_stats = hide_public_stats
        self.dashboard_key = (
            dashboard_key
            if dashboard_key is not None
            else os.environ.get("DASHBOARD_KEY", "").strip()
        )
        self._server: asyncio.AbstractServer | None = None

    def _is_authorized(self, raw_target: str) -> bool:
        if not self.hide_public_stats:
            return True
        if not self.dashboard_key:
            return False
        query = parse_qs(urlsplit(raw_target).query)
        provided = (query.get("key") or [""])[0].strip()
        return bool(provided) and hmac.compare_digest(provided, self.dashboard_key)

    @staticmethod
    def _public_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
        return {
            "running": True,
            "version": snapshot.get("version", "1.0.0"),
            "uptime_seconds": snapshot.get("uptime_seconds", 0),
            "uptime_human": snapshot.get("uptime_human", "0м"),
        }

    async def start(self) -> None:
        try:
            self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
            logger.info("Веб-панель и healthcheck запущены: http://%s:%d/", self.host, self.port)
        except OSError as exc:
            if os.environ.get("PORT"):
                raise
            logger.warning("Пропуск локального веб-порта %s:%d (%s) — бот продолжает работу.", self.host, self.port, exc)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw_line:
                return
            parts = raw_line.decode("utf-8", errors="ignore").split()
            method = parts[0].upper() if len(parts) >= 1 else "GET"
            raw_target = parts[1] if len(parts) >= 2 else "/"
            path = urlsplit(raw_target).path or "/"

            # Drain request headers
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=3.0)
                if not line or line in (b"\r\n", b"\n"):
                    break

            snapshot = self._status_provider()
            authorized = self._is_authorized(raw_target)

            if path in ("/health", "/healthz", "/api/status"):
                payload = snapshot if authorized else self._public_snapshot(snapshot)
                body = json.dumps({"status": "ok", **payload}, ensure_ascii=False).encode("utf-8")
                await self._send_response(
                    writer,
                    status="200 OK",
                    content_type="application/json; charset=utf-8",
                    body=b"" if method == "HEAD" else body,
                    content_length=len(body),
                )
            elif path == "/":
                page = (
                    self._render_html(snapshot)
                    if authorized
                    else self._render_public_html(snapshot)
                ).encode("utf-8")
                await self._send_response(
                    writer,
                    status="200 OK",
                    content_type="text/html; charset=utf-8",
                    body=b"" if method == "HEAD" else page,
                    content_length=len(page),
                )
            else:
                body = b"Not Found"
                await self._send_response(
                    writer,
                    status="404 Not Found",
                    content_type="text/plain; charset=utf-8",
                    body=b"" if method == "HEAD" else body,
                    content_length=len(body),
                )
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter,
        *,
        status: str,
        content_type: str,
        body: bytes,
        content_length: int,
    ) -> None:
        header = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {content_length}\r\n"
            f"Cache-Control: no-store\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(header + body)
        await writer.drain()

    @staticmethod
    def _render_html(s: dict[str, Any]) -> str:
        esc = lambda v: html.escape(str(v))
        bal = s.get("kosell_balance")
        bal_str = f"{bal:.2f} {s.get('currency_symbol', '₽')}" if bal is not None else "—"
        locked = s.get("balance_locked", False)
        badge_cls = "err" if locked else "ok"
        badge_txt = "ЛОТЫ ОТКЛЮЧЕНЫ (НИЗКИЙ БАЛАНС)" if locked else "РАБОТАЕТ 24/7"
        return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>KosellRentalBot — Статус</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #0f1117; color: #e5e7eb; margin: 0; padding: 24px; }}
  .wrap {{ max-width: 780px; margin: 0 auto; }}
  .card {{ background: #181b23; border: 1px solid #262b38; border-radius: 14px;
          padding: 20px 24px; margin-bottom: 16px; }}
  h1 {{ margin: 0 0 8px; font-size: 24px; }}
  .badge {{ display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 12px; font-weight: 700; }}
  .badge.ok {{ background: #14532d; color: #86efac; }}
  .badge.err {{ background: #7f1d1d; color: #fca5a5; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-top: 14px; }}
  .metric {{ background: #11131a; border-radius: 10px; padding: 14px; border: 1px solid #232735; }}
  .label {{ font-size: 12px; color: #9ca3af; }}
  .val {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
  .muted {{ color: #9ca3af; font-size: 13px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>🤖 KosellRentalBot</h1>
    <span class="badge {badge_cls}">{badge_txt}</span>
    <p class="muted" style="margin-top:10px;">
      FunPay: <b>{esc(s.get("funpay_username", "подключение..."))}</b> &nbsp;|&nbsp;
      Аптайм: <b>{esc(s.get("uptime_human", "0м"))}</b> &nbsp;|&nbsp;
      ИИ-ответчик: <b>{"ВКЛ" if s.get("ai_enabled") else "ВЫКЛ"}</b>
    </p>
    <div class="grid">
      <div class="metric"><div class="label">Баланс KOSell</div><div class="val">{esc(bal_str)}</div></div>
      <div class="metric"><div class="label">Активных лотов</div><div class="val">{esc(s.get("active_lots", 0))} / {esc(s.get("managed_lots", 0))}</div></div>
      <div class="metric"><div class="label">Выдано аренд</div><div class="val">{esc(s.get("delivered_orders", 0))}</div></div>
      <div class="metric"><div class="label">Чистая прибыль</div><div class="val">{esc(s.get("total_profit", 0))} {esc(s.get("currency_symbol", "₽"))}</div></div>
    </div>
  </div>
  <div class="card">
    <div class="label">Последняя синхронизация лотов (1 / 3 / 6 / 12 / 24 ч)</div>
    <p style="margin:6px 0 0;">{esc(s.get("last_sync_summary", "—"))}</p>
    <p class="muted" style="margin:8px 0 0;">JSON health endpoint: <code>/health</code></p>
  </div>
</div>
</body>
</html>"""

    @staticmethod
    def _render_public_html(s: dict[str, Any]) -> str:
        esc = lambda v: html.escape(str(v))
        return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Cloud Worker — Online 24/7</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #0f1117; color: #e5e7eb; margin: 0; padding: 32px; }}
  .wrap {{ max-width: 540px; margin: 40px auto; }}
  .card {{ background: #181b23; border: 1px solid #262b38; border-radius: 14px; padding: 24px 28px; }}
  h1 {{ margin: 0 0 10px; font-size: 22px; }}
  .badge {{ display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 12px;
           font-weight: 700; background: #14532d; color: #86efac; }}
  .muted {{ color: #9ca3af; font-size: 13px; margin-top: 14px; line-height: 1.5; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>☁️ Cloud Automation Service</h1>
    <span class="badge">ONLINE 24/7</span>
    <p class="muted">
      Статус: <b>Активен</b> &nbsp;|&nbsp;
      Аптайм: <b>{esc(s.get("uptime_human", "0м"))}</b> &nbsp;|&nbsp;
      Версия: <b>v{esc(s.get("version", "1.0.0"))}</b><br>
      Приватная статистика скрыта в публичном режиме. Healthcheck: <code>/health</code>
    </p>
  </div>
</div>
</body>
</html>"""
