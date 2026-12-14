"""Weekly legal registry check via DaData. NEVER infer ZSK colours from DaData.

Writes only the private monitoring spreadsheet, never the source or catalog.
Any legal uncertainty or known critical signal is fail-closed for publication.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

import gspread
from google.oauth2.service_account import Credentials

DADATA_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party"
SOURCE_URL = "https://dadata.ru/api/find-party/"
SHEET_NAME = "Реестр"
HISTORY_NAME = "История изменений"
RISK_STATES = {"Ликвидация", "Ликвидирована", "Реорганизация", "Банкротство", "Не найдено", "Нужна проверка"}
STATUSES = {
    "ACTIVE": "Действует",
    "LIQUIDATING": "Ликвидация",
    "LIQUIDATED": "Ликвидирована",
    "REORGANIZING": "Реорганизация",
    "BANKRUPT": "Банкротство",
}

log = logging.getLogger("bwg-monitor")


def inn_quality(raw: str) -> str:
    inn = str(raw or "").strip()
    if not inn:
        return "Не указан"
    if not re.fullmatch(r"(?:\d{10}|\d{12})", inn):
        return "Ошибочный формат"
    digits = [int(x) for x in inn]

    def digit(weights):
        return sum(a * b for a, b in zip(digits, weights)) % 11 % 10

    if len(digits) == 10:
        valid = digit([2, 4, 10, 3, 5, 9, 4, 6, 8]) == digits[9]
    else:
        valid = (
            digit([7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == digits[10]
            and digit([3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == digits[11]
        )
    return "Корректный" if valid else "Ошибочная контрольная сумма"


def interpret(payload: dict, inn: str) -> tuple[str, str]:
    """Return legal status and risk details; never represent ZSK."""
    records = payload.get("suggestions")
    if not isinstance(records, list):
        return "Нужна проверка", "Ответ API без массива suggestions"
    same = [
        suggestion.get("data") or {} for suggestion in records
        if str((suggestion.get("data") or {}).get("inn", "")) == inn
    ]
    if not same:
        return "Не найдено", "Нет точного совпадения ИНН в ответе DaData"
    record = next((r for r in same if r.get("branch_type") == "MAIN"), same[0])
    state = record.get("state") or {}
    code = state.get("status")
    status = STATUSES.get(code, "Нужна проверка")
    risks = []
    if status != "Действует":
        risks.append("Юридический статус: " + status)
    if record.get("invalid") is True:
        risks.append("Есть признак недостоверности в данных DaData")
    if not risks:
        risks.append("Иные риски, включая ЗСК, не проверены")
    return status, "; ".join(risks)


def lookup(inn: str, api_key: str) -> dict:
    request = urllib.request.Request(
        DADATA_URL,
        data=json.dumps({"query": inn, "branch_type": "MAIN"}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": "Token " + api_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.load(response)


def _values(row, idx):
    return row[idx] if idx < len(row) else ""


def _stamp():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _batch_update(spreadsheet, updates):
    for i in range(0, len(updates), 80):
        spreadsheet.values_batch_update({
            "valueInputOption": "RAW",
            "data": updates[i : i + 80],
        })


def refresh_source(source_sheet, reg_sheet, source_rows_sheet) -> int:
    """Append new exact INNs only; never rewrite existing manually curated rows."""
    if not source_sheet:
        return 0
    known = {_values(r, 0).strip() for r in reg_sheet.get_all_values()[1:] if _values(r, 0).strip()}
    history = {_values(r, 0) for r in source_rows_sheet.get_all_values()[1:]}
    append_register = []
    append_source = []
    source_rows = source_sheet.get("A2:I10000", value_render_option="FORMATTED_VALUE")
    for idx, row in enumerate(source_rows, start=2):
        company = _values(row, 0).strip()
        inn = _values(row, 1).strip()
        if not company and not inn:
            continue
        if str(idx) not in history:
            append_source.append([
                str(idx), company, inn, _values(row, 2), _values(row, 3),
                _values(row, 8), "Новая строка из источника",
                "https://docs.google.com/spreadsheets/d/" + os.environ["SOURCE_SPREADSHEET_ID"]
                + "/edit#gid=229710830&range=A" + str(idx),
            ])
        if not inn or inn in known:
            continue
        known.add(inn)
        q = inn_quality(inn)
        append_register.append([
            inn, company, idx, 1, q, "Не проверено", "", "Не проверено",
            "Не проверено", "", "Не подтверждена", "", "Нет",
            "Подключить DaData API" if q == "Корректный" else "Уточнить ИНН",
            "https://docs.google.com/spreadsheets/d/" + os.environ["SOURCE_SPREADSHEET_ID"]
            + "/edit#gid=229710830&range=A" + str(idx),
            "", "Ожидает API", "Добавлено из исходной таблицы",
        ])
    if append_source:
        source_rows_sheet.append_rows(append_source, value_input_option="RAW")
    if append_register:
        reg_sheet.append_rows(append_register, value_input_option="RAW")
    return len(append_register)


def notify_internal(message: str) -> None:
    token = os.environ.get("MONITOR_TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("MONITOR_TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    endpoint = "https://api.telegram.org/bot" + token + "/sendMessage"
    request = urllib.request.Request(
        endpoint, data=json.dumps({
            "chat_id": chat_id, "text": message[:3500],
            "disable_web_page_preview": True
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15):
            pass
    except Exception:
        log.exception("Could not send INTERNAL monitoring notice")



def classify_simple(quality: str, legal_status: str, risk: str) -> tuple[str, str]:
    """Compact 7-column view, never a substitute for confirmed ZSK."""
    if quality != "Корректный":
        return "ОШИБКА ИНН", "ИНН: " + quality.lower()
    if legal_status in {"Ликвидирована", "Банкротство"}:
        return "КРИТИЧНО", "Юридический статус: " + legal_status.lower()
    if (legal_status in {"Ликвидация", "Реорганизация"}
            or "недостоверност" in risk.lower()):
        return "РИСК", risk or ("Юридический статус: " + legal_status.lower())
    if legal_status == "Действует":
        return "ДЕЙСТВУЕТ", "Регистрация действующая. Прочие риски не проверены"
    return "ПРОВЕРИТЬ", risk or "Юридический статус не подтверждён"


def run_simple(monitor, api_key: str) -> None:
    """One-sheet format: header row 4, A:G = company, INN, result,
    reason, last verified date, manually verified ZSK, extra notes.

    Leave F/G untouched. Never overwrite manual commercial notes or ZSK.
    No extra tabs; changes are reported in job log and optional internal chat.
    """
    worksheet = monitor.worksheet("Компании")
    rows = worksheet.get("A5:G10000", value_render_option="FORMATTED_VALUE")
    updates, alerts = [], []
    checked, errors, bad_inns = 0, 0, 0
    now = _stamp()
    for rownum, row in enumerate(rows, start=5):
        company = _values(row, 0).strip()
        inn = _values(row, 1).strip()
        if not company and not inn:
            continue
        quality = inn_quality(inn)
        prior = _values(row, 2).strip()
        if quality != "Корректный":
            bad_inns += 1
            tag, reason = classify_simple(quality, "", "")
            if prior != tag or _values(row, 3) != reason:
                updates.append({"range": f"'Компании'!C{rownum}:D{rownum}",
                                "values": [[tag, reason]]})
            # No API contact and no fabricated 'last checked' timestamp.
            continue
        try:
            legal, risk = interpret(lookup(inn, api_key), inn)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 429):
                raise SystemExit("DaData authentication/quota HTTP " + str(error.code)
                                 + ". Previously verified statuses retained.") from error
            errors += 1
            log.warning("DaData failed for row %d: HTTP %d", rownum, error.code)
            continue
        except Exception as error:
            errors += 1
            log.warning("Lookup failed for row %d: %s", rownum, type(error).__name__)
            continue
        tag, reason = classify_simple(quality, legal, risk)
        updates.append({"range": f"'Компании'!C{rownum}:E{rownum}",
                        "values": [[tag, reason, now[:10]]]})
        checked += 1
        if prior not in ("", "ПРОВЕРИТЬ", "ОШИБКА ИНН") and prior != tag:
            alerts.append(f"{company} ({inn}): {prior} → {tag}; {reason}")
        if prior in ("", "ПРОВЕРИТЬ") and tag in ("КРИТИЧНО", "РИСК"):
            alerts.append(f"{company} ({inn}): выявлен {tag}; {reason}")
        time.sleep(0.13)
    if updates:
        _batch_update(monitor, updates)
    log.info("Compact monitor checked=%d, API-errors=%d, invalid INNs=%d, status changes=%d",
             checked, errors, bad_inns, len(alerts))
    if alerts:
        notify_internal("BW Group · Риски компаний\n" + "\n".join(alerts[:25])
                        + (f"\nЕщё {len(alerts)-25} — см. таблицу." if len(alerts)>25 else ""))
    if errors:
        raise SystemExit(f"DaData unavailable for {errors} companies; "
                         "the last verified dates for those companies were retained.")

def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    api_key = os.environ.get("DADATA_API_KEY", "").strip()
    spreadsheet_id = os.environ.get("MONITOR_SPREADSHEET_ID", "").strip()
    account = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not all([api_key, spreadsheet_id, account]):
        raise SystemExit(
            "MONITOR NOT ACTIVE: add DADATA_API_KEY, MONITOR_SPREADSHEET_ID "
            "and GOOGLE_SERVICE_ACCOUNT_JSON as GitHub Actions secrets. "
            "No company statuses were changed."
        )
    credentials = Credentials.from_service_account_info(
        json.loads(account),
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    sheets = gspread.authorize(credentials)
    monitor = sheets.open_by_key(spreadsheet_id)
    try:
        monitor.worksheet("Компании")
    except gspread.WorksheetNotFound:
        pass
    else:
        run_simple(monitor, api_key)
        return
    registry = monitor.worksheet(SHEET_NAME)
    source_rows = monitor.worksheet("Исходные строки")
    history = monitor.worksheet(HISTORY_NAME)
    source = None
    if os.environ.get("SOURCE_SPREADSHEET_ID"):
        source_book = sheets.open_by_key(os.environ["SOURCE_SPREADSHEET_ID"])
        source = source_book.worksheet("ЗСК_контроль")
    imported = refresh_source(source, registry, source_rows)
    rows = registry.get_all_values()[1:]
    now = _stamp()
    updates = []
    events = []
    changed = []
    checked = 0
    errors = 0
    for sheet_row, row in enumerate(rows, start=2):
        inn = _values(row, 0).strip()
        if inn_quality(inn) != "Корректный":
            continue
        old_status = _values(row, 5) or "Не проверено"
        old_risk = _values(row, 7) or "Не проверено"
        old_allowed = _values(row, 12) or "Нет"
        try:
            payload = lookup(inn, api_key)
            status, risk = interpret(payload, inn)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 429):
                raise SystemExit("DaData authentication/quota error HTTP " + str(error.code)
                                 + ". Check API key/quota; no further writes.") from error
            errors += 1
            updates.append({"range": f"'Реестр'!P{sheet_row}:Q{sheet_row}",
                            "values": [[now, "Ошибка DaData HTTP " + str(error.code)]]})
            continue
        except Exception as error:
            errors += 1
            log.warning("DaData lookup unavailable for INN row %s (%s)", sheet_row, type(error).__name__)
            updates.append({"range": f"'Реестр'!P{sheet_row}:Q{sheet_row}",
                            "values": [[now, "Ошибка связи; прежний статус сохранён"]]})
            continue

        checked += 1
        updates.extend([
            {"range": f"'Реестр'!F{sheet_row}:H{sheet_row}",
             "values": [[status, now[:10], risk]]},
            {"range": f"'Реестр'!O{sheet_row}:Q{sheet_row}",
             "values": [[SOURCE_URL, now, "Проверено через DaData API"]]},
        ])
        if status != old_status:
            events.append([now, inn, _values(row, 1), "Юр. статус",
                           old_status, status, SOURCE_URL, "Автоматическая проверка"])
        if risk != old_risk:
            events.append([now, inn, _values(row, 1), "Признаки риска",
                           old_risk, risk, SOURCE_URL, "Автоматическая проверка"])
        if (status in RISK_STATES or "недостоверности" in risk.lower()) and old_allowed == "Да":
            updates.append({"range": f"'Реестр'!M{sheet_row}", "values": [["Нет"]]})
            events.append([now, inn, _values(row, 1), "Допуск в канал",
                           "Да", "Нет", SOURCE_URL, "Автоблокировка из-за риска"])
        if old_status not in ("", "Не проверено") and status != old_status:
            changed.append(f"{inn}: {old_status} → {status}")
        if old_status in ("", "Не проверено") and status in RISK_STATES:
            changed.append(f"{inn}: ПЕРВАЯ ПРОВЕРКА — {status}")
        time.sleep(0.13)
    if updates:
        _batch_update(monitor, updates)
    if events:
        for i in range(0, len(events), 100):
            history.append_rows(events[i:i+100], value_input_option="RAW")
    log.info("Result: checked=%d, errors=%d, imported=%d, events=%d, alerted=%d",
             checked, errors, imported, len(events), len(changed))
    if changed:
        notify_internal("BW Group · Изменения мониторинга компаний\n" +
                        "\n".join(changed[:30]) +
                        (f"\nИ ещё {len(changed)-30} изменений в Google Sheets." if len(changed)>30 else ""))
    if errors:
        raise SystemExit(f"{errors} lookups failed. Check log and retry failed rows only; "
                         "never infer positive statuses from API errors.")


if __name__ == "__main__":
    main()
