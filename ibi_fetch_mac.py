#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ibi_fetch_mac.py — запасной канал данных IBI (запуск с мака, пока малина лежит).

Повторяет утренний прогон HA: tickers.txt -> Twelve Data -> data/ТИКЕР.csv (1day, 500 баров)
+ data/ТИКЕР_1h.csv (1h, 2000 баров) -> data/_status.txt -> git commit + push.
Файлы перезаписываются целиком (как на малине: полная перезапись, сплиты самоисцеляются).

v1.1 (17.12): HTTP 429 (настоящий, не JSON) теперь распознаётся как лимит —
пауза 61 с и повтор, а не «network» со sleep 10 (так 17.12 отвалились ACLS/CLX);
ретраев на лимит — до 4.

УСТАНОВКА (один раз):
  1. git clone https://github.com/pavlyku-ux/ibi-data.git ~/ibi-data   (если клона ещё нет)
  2. Положи ключ Twelve Data в переменную окружения:
       echo 'export TWELVEDATA_API_KEY="ТВОЙ_КЛЮЧ"' >> ~/.zshrc && source ~/.zshrc
     (или передавай флагом --key)

ЗАПУСК (вручную, в любой момент после закрытия США):
  cd ~/ibi-data && python3 ibi_fetch_mac.py

Полезные флаги:
  --rpm 8        лимит запросов в минуту (free-план Twelve Data = 8; Grow = 55)
  --only QQQ,SPY прогнать только часть тикеров (быстрая проверка)
  --no-push      скачать и записать, но не пушить (посмотреть глазами)
  --no-hourly    без часовиков (вдвое быстрее; сверке хватит дневных, но лестница 240-мин не посчитается)
  --repo PATH    путь к клону ibi-data (по умолчанию — текущая папка)

Расписание (опционально, мак должен не спать):  crontab -e
  0 6 * * 2-6 cd $HOME/ibi-data && /usr/bin/python3 ibi_fetch_mac.py >> fetch.log 2>&1

Только стандартная библиотека — ничего ставить не нужно.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

API_URL = "https://api.twelvedata.com/time_series"
DAILY_BARS = 500
HOURLY_BARS = 2000


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


class Throttle:
    """Не чаще rpm запросов в минуту (скользящее окно)."""

    def __init__(self, rpm):
        self.rpm = max(1, rpm)
        self.stamps = []

    def wait(self):
        now = time.time()
        self.stamps = [t for t in self.stamps if now - t < 60.0]
        if len(self.stamps) >= self.rpm:
            pause = 60.0 - (now - self.stamps[0]) + 0.5
            if pause > 0:
                time.sleep(pause)
        self.stamps.append(time.time())


def td_request(params, throttle, retries=4):
    """Один запрос к Twelve Data с ретраем на 429 (HTTP и JSON) и сетевые ошибки."""
    url = API_URL + "?" + urllib.parse.urlencode(params)
    last_err = None
    for attempt in range(retries + 1):
        throttle.wait()
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:  # лимит плана, прилетевший настоящим HTTP 429
                last_err = "429 rate limit (http)"
                log(f"    429 (HTTP) — жду 61 с, попытка {attempt + 1}/{retries + 1}")
                time.sleep(61)
                continue
            last_err = f"network: {e}"
            time.sleep(10)
            continue
        except Exception as e:  # сеть, таймаут, кривой JSON
            last_err = f"network: {e}"
            time.sleep(10)
            continue
        if isinstance(payload, dict) and payload.get("status") == "error":
            code = payload.get("code")
            msg = payload.get("message", "")
            if code == 429:  # упёрлись в лимит плана — подождать минуту
                last_err = "429 rate limit"
                log(f"    429 (JSON) — жду 61 с, попытка {attempt + 1}/{retries + 1}")
                time.sleep(61)
                continue
            return None, f"api {code}: {msg[:120]}"
        values = payload.get("values") if isinstance(payload, dict) else None
        if not values:
            return None, "empty response"
        return values, None
    return None, last_err or "unknown error"


def write_csv(path, values, hourly):
    """values от Twelve Data (новые -> старые). Пишем по возрастанию даты, как малина."""
    rows = list(reversed(values))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("Date,Open,High,Low,Close,Volume\n")
        for v in rows:
            dt = v.get("datetime", "")
            if not hourly:
                dt = dt[:10]  # у дневных — только дата
            vol = v.get("volume", "0") or "0"
            f.write(f"{dt},{v['open']},{v['high']},{v['low']},{v['close']},{vol}\n")
    os.replace(tmp, path)
    last_date = rows[-1].get("datetime", "")[:10] if rows else "?"
    return len(rows), last_date


def main():
    ap = argparse.ArgumentParser(description="Запасной прогон данных IBI с мака")
    ap.add_argument("--repo", default=".", help="путь к клону ibi-data")
    ap.add_argument("--key", default=os.environ.get("TWELVEDATA_API_KEY", ""),
                    help="ключ Twelve Data (или переменная TWELVEDATA_API_KEY)")
    ap.add_argument("--rpm", type=int, default=8,
                    help="запросов в минуту (free=8, Grow=55); по умолчанию 8")
    ap.add_argument("--only", default="", help="список тикеров через запятую вместо всего tickers.txt")
    ap.add_argument("--no-hourly", action="store_true", help="не качать часовики *_1h.csv")
    ap.add_argument("--no-push", action="store_true", help="не делать git commit/push")
    args = ap.parse_args()

    repo = os.path.abspath(os.path.expanduser(args.repo))
    tickers_file = os.path.join(repo, "tickers.txt")
    data_dir = os.path.join(repo, "data")
    if not os.path.isfile(tickers_file):
        sys.exit(f"Не найден {tickers_file} — запусти из клона ibi-data или укажи --repo")
    if not args.key:
        sys.exit("Нет ключа Twelve Data: задай TWELVEDATA_API_KEY или --key")
    os.makedirs(data_dir, exist_ok=True)

    if args.only:
        tickers = [t.strip().upper() for t in args.only.split(",") if t.strip()]
    else:
        with open(tickers_file, encoding="utf-8") as f:
            tickers = [ln.strip().upper() for ln in f
                       if ln.strip() and not ln.strip().startswith("#")]
    log(f"Тикеров: {len(tickers)}; запросов ~{len(tickers) * (1 if args.no_hourly else 2)}; "
        f"лимит {args.rpm}/мин")

    throttle = Throttle(args.rpm)
    status_lines = [f"run: {datetime.now().strftime('%Y-%m-%dT%H:%M:%S')} (mac backup)"]
    failures = []

    for i, t in enumerate(tickers, 1):
        # дневные
        values, err = td_request({
            "symbol": t, "interval": "1day", "outputsize": DAILY_BARS,
            "timezone": "America/New_York", "apikey": args.key,
        }, throttle)
        if err:
            status_lines.append(f"{t}: FAIL [twelvedata], {err}")
            failures.append(t)
            log(f"({i}/{len(tickers)}) {t}: ОШИБКА дневных — {err}")
        else:
            n, last = write_csv(os.path.join(data_dir, f"{t}.csv"), values, hourly=False)
            status_lines.append(f"{t}: OK [twelvedata], {n} bars, last {last}")
            log(f"({i}/{len(tickers)}) {t}: дневные {n} баров, последний {last}")

        # часовики
        if not args.no_hourly:
            values, err = td_request({
                "symbol": t, "interval": "1h", "outputsize": HOURLY_BARS,
                "timezone": "America/New_York", "apikey": args.key,
            }, throttle)
            if err:
                status_lines.append(f"{t}_1h: FAIL, {err}")
                failures.append(f"{t}_1h")
            else:
                n, _ = write_csv(os.path.join(data_dir, f"{t}_1h.csv"), values, hourly=True)
                status_lines.append(f"{t}_1h: OK, {n} bars")

    with open(os.path.join(data_dir, "_status.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(status_lines) + "\n")

    if failures:
        log(f"С ошибками: {', '.join(sorted(set(failures)))}")

    if args.no_push:
        log("Готово (без push — флаг --no-push).")
        return

    def git(*cmd):
        return subprocess.run(["git", "-C", repo] + list(cmd),
                              capture_output=True, text=True)

    git("add", "data")
    diff = git("diff", "--cached", "--quiet")
    if diff.returncode == 0:
        log("Git: изменений нет, пушить нечего.")
        return
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    c = git("commit", "-m", f"data: backup run from mac {stamp}")
    if c.returncode != 0:
        log("Git commit не прошёл:\n" + c.stderr.strip())
        return
    p = git("push")
    if p.returncode != 0:
        log("Git push не прошёл (данные закоммичены локально):\n" + p.stderr.strip())
        return
    log("Запушено в ibi-data. Можно запускать сверку.")


if __name__ == "__main__":
    main()
