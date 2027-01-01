#!/usr/bin/env python3
"""rss-curator: RSSの新着記事をLLMで判定し、読む価値のあるものだけSlackに通知する。

参考: https://zenn.dev/catatsuy/articles/ae2dcf867e7404 の構成を
Gemini API 無料枠 + GitHub Actions で完全無料に置き換えたもの。
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests
import trafilatura
import yaml

ROOT = Path(__file__).resolve().parent

# ---- 設定(環境変数で上書き可能) ----
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
# メインモデルが混雑(503)やレート制限で使えないとき、代わりに試す軽量モデル。
# 空文字にするとフォールバックしない。
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-flash-lite-latest")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
STATE_FILE = Path(os.environ.get("STATE_FILE", str(ROOT / "state-data" / "processed.json")))
FEEDS_FILE = Path(os.environ.get("FEEDS_FILE", str(ROOT / "feeds.yaml")))
CRITERIA_FILE = Path(os.environ.get("CRITERIA_FILE", str(ROOT / "criteria.md")))

SCORE_THRESHOLD = float(os.environ.get("SCORE_THRESHOLD", "1.2"))
MAX_AGE_DAYS = int(os.environ.get("MAX_AGE_DAYS", "3"))
MAX_ARTICLES_PER_RUN = int(os.environ.get("MAX_ARTICLES_PER_RUN", "15"))
SLEEP_BETWEEN_CALLS = float(os.environ.get("SLEEP_BETWEEN_CALLS", "7"))  # 無料枠 ~10RPM 対策
MAX_BODY_CHARS = int(os.environ.get("MAX_BODY_CHARS", "20000"))
STATE_RETENTION_DAYS = int(os.environ.get("STATE_RETENTION_DAYS", "90"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"  # 1ならSlack通知せず標準出力に出すだけ

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

JUDGE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "p0": {"type": "NUMBER", "description": "評価0(知見が乏しい)の確率"},
        "p1": {"type": "NUMBER", "description": "評価1(一定の知見があるが限定的)の確率"},
        "p2": {"type": "NUMBER", "description": "評価2(高い価値がある)の確率"},
        "reason": {"type": "STRING", "description": "判定理由の短い説明"},
    },
    "required": ["p0", "p1", "p2"],
}

INTRO_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "bullets": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
            "description": "「読むと何が分かるか」を示す3〜5個の箇条書き(日本語)",
        }
    },
    "required": ["bullets"],
}


class RateLimited(Exception):
    """リトライしても429が解消しなかった。今回の実行を打ち切る合図。"""


# ---------------------------------------------------------------- Gemini

def _call_model(model: str, prompt: str, schema: dict, attempts: int = 3) -> dict:
    """指定モデルでGemini APIを構造化出力(JSON)で呼ぶ。429/5xxは指数バックオフでリトライ。"""
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "responseSchema": schema,
        },
    }
    url = GEMINI_URL.format(model=model)
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    last_err = None
    for attempt in range(attempts):
        try:
            resp = requests.post(url, headers=headers, json=body, timeout=120)
        except requests.RequestException as e:
            last_err = e
            time.sleep(min(45, 5 * 2**attempt))
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            last_err = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            time.sleep(min(45, 5 * 2**attempt))
            continue
        resp.raise_for_status()
        data = resp.json()
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            raise RuntimeError(f"Geminiの応答を解釈できません: {e}: {str(data)[:500]}")
    raise RateLimited(f"リトライ上限に達しました({model}): {last_err}")


def gemini_generate(prompt: str, schema: dict) -> dict:
    """メインモデルで試し、混雑やレート制限が続いたらフォールバックモデルに切り替える。"""
    models = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models.append(GEMINI_FALLBACK_MODEL)
    last_err = None
    for i, model in enumerate(models):
        try:
            return _call_model(model, prompt, schema)
        except RateLimited as e:
            last_err = e
            if i + 1 < len(models):
                print(f"    {model} が応答しないため {models[i + 1]} に切り替えます")
    raise last_err


def judge(criteria: str, title: str, body_md: str) -> tuple[float, str]:
    """記事を3段階評価の確率で判定し、スコア(= p1 + 2*p2)を返す。"""
    prompt = f"""あなたは技術記事のキュレーターです。以下の「読みたい記事の条件」に照らして、
記事を次の3段階で評価したとき、それぞれの評価になる確率 p0, p1, p2 を出してください。
確率の合計は1にしてください。

- 0: 読者にとって知見が乏しい
- 1: 一定の知見があるが限定的
- 2: 高い価値がある

# 読みたい記事の条件
{criteria}

# 記事タイトル
{title}

# 記事本文(Markdown)
{body_md}
"""
    result = gemini_generate(prompt, JUDGE_SCHEMA)
    p0 = max(0.0, float(result.get("p0", 0)))
    p1 = max(0.0, float(result.get("p1", 0)))
    p2 = max(0.0, float(result.get("p2", 0)))
    total = p0 + p1 + p2
    if total <= 0:
        return 0.0, "確率が取得できませんでした"
    p1, p2 = p1 / total, p2 / total
    score = p1 + 2 * p2
    return score, str(result.get("reason", ""))


def make_intro(title: str, body_md: str) -> list[str]:
    """「読むと何が分かるか」を示す3〜5項目の日本語の箇条書きを作る(詳細な要約はしない)。"""
    prompt = f"""次の技術記事について、「読むと何が分かるか」を日本語の箇条書き3〜5項目で書いてください。
記事の内容を詳細に要約するのではなく、読むかどうかを判断できる紹介にしてください。
各項目は1文で簡潔に。

# 記事タイトル
{title}

# 記事本文(Markdown)
{body_md}
"""
    result = gemini_generate(prompt, INTRO_SCHEMA)
    bullets = [str(b).strip() for b in result.get("bullets", []) if str(b).strip()]
    return bullets[:5]


# ---------------------------------------------------------------- 記事取得

def strip_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()


def fetch_body_markdown(url: str, fallback_summary: str) -> str:
    """記事本文を取得してMarkdownにする。失敗したらRSSのsummaryで代用。"""
    try:
        downloaded = trafilatura.fetch_url(url)
        if downloaded:
            extracted = trafilatura.extract(
                downloaded, output_format="markdown", include_comments=False
            )
            if extracted and len(extracted) > 200:
                return extracted[:MAX_BODY_CHARS]
    except Exception as e:
        print(f"    本文抽出に失敗({e})。RSSのsummaryで代用します。")
    return strip_html(fallback_summary)[:MAX_BODY_CHARS]


def entry_keys(entry) -> list[str]:
    """記事の同一性判定に使うキー。guid/idとリンクURLの両方を返す。
    同じ記事が複数フィード(Zennの複数トピック、はてブ経由など)に現れても、
    guidの形式が違ってもURLで照合できるように両方で管理する。"""
    keys = []
    for k in (entry.get("id"), entry.get("link")):
        if k and k not in keys:
            keys.append(k)
    return keys


def entry_datetime(entry):
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if not t:
        return None
    return datetime(*t[:6], tzinfo=timezone.utc)


# ---------------------------------------------------------------- 通知・状態

def notify_slack(title: str, link: str, score: float, bullets: list[str]):
    lines = [f"*<{link}|{title}>*  (score {score:.2f})"]
    lines += [f"• {b}" for b in bullets]
    payload = {"text": "\n".join(lines), "unfurl_links": False}
    if DRY_RUN:
        print("---- DRY_RUN: Slack通知の内容 ----")
        print(payload["text"])
        print("----------------------------------")
        return
    resp = requests.post(SLACK_WEBHOOK_URL, json=payload, timeout=30)
    resp.raise_for_status()


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"processed": {}}


def save_state(state: dict):
    # 古いエントリを掃除してファイルが育ちすぎないようにする
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
    state["processed"] = {
        k: v for k, v in state["processed"].items() if v.get("ts", "9999") >= cutoff
    }
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8"
    )


def mark_processed(state: dict, eid: str, **extra):
    state["processed"][eid] = {"ts": datetime.now(timezone.utc).isoformat(), **extra}


def mark_entry(state: dict, entry, **extra):
    """記事をguid/idとリンクURLの両方のキーで処理済みにする。"""
    for k in entry_keys(entry):
        mark_processed(state, k, **extra)


# ---------------------------------------------------------------- メイン

def main() -> int:
    if not DRY_RUN and not SLACK_WEBHOOK_URL:
        print("SLACK_WEBHOOK_URL が設定されていません", file=sys.stderr)
        return 1
    if not GEMINI_API_KEY:
        print("GEMINI_API_KEY が設定されていません", file=sys.stderr)
        return 1

    criteria = CRITERIA_FILE.read_text(encoding="utf-8")
    feeds_cfg = yaml.safe_load(FEEDS_FILE.read_text(encoding="utf-8")) or {}
    feed_urls = feeds_cfg.get("feeds") or []
    if not feed_urls:
        print("feeds.yaml にフィードが1つもありません", file=sys.stderr)
        return 1

    first_run = not STATE_FILE.exists()
    state = load_state()
    now = datetime.now(timezone.utc)
    min_dt = now - timedelta(days=MAX_AGE_DAYS)

    # 新着エントリを集める(処理済み・同一実行内の重複は除外)
    candidates = []
    seen_this_run: set[str] = set()
    for feed_url in feed_urls:
        print(f"フィード取得: {feed_url}")
        parsed = feedparser.parse(feed_url)
        if parsed.bozo and not parsed.entries:
            print(f"  取得失敗: {getattr(parsed, 'bozo_exception', '')}", file=sys.stderr)
            continue
        for entry in parsed.entries:
            keys = entry_keys(entry)
            if not keys:
                continue
            if any(k in state["processed"] for k in keys):
                continue
            if any(k in seen_this_run for k in keys):
                continue  # 別フィードに同じ記事があった(重複)
            seen_this_run.update(keys)
            candidates.append(entry)

    if first_run:
        # 初回は過去記事の洪水を避けるため、既存エントリを既読扱いにして終わる
        for entry in candidates:
            mark_entry(state, entry, seeded=True)
        save_state(state)
        print(f"初回実行: 既存の {len(candidates)} 件を既読として登録しました。"
              "次回以降の新着から判定します。")
        return 0

    # 新しい順に、古すぎるものは既読化だけして除外
    fresh = []
    for entry in candidates:
        dt = entry_datetime(entry)
        if dt is not None and dt < min_dt:
            mark_entry(state, entry, skipped="too_old")
        else:
            fresh.append((dt or now, entry))
    fresh.sort(key=lambda x: x[0], reverse=True)

    todo = fresh[:MAX_ARTICLES_PER_RUN]
    print(f"新着 {len(fresh)} 件中 {len(todo)} 件を処理します(残りは次回)")

    notified = 0
    try:
        for dt, entry in todo:
            title = strip_html(entry.get("title", "(no title)"))
            link = entry.get("link", "")
            print(f"  判定中: {title}")
            body_md = fetch_body_markdown(link, entry.get("summary", ""))
            if len(body_md) < 100:
                print("    本文がほぼ取得できなかったためスキップ(既読化)")
                mark_entry(state, entry, skipped="no_body")
                continue

            score, reason = judge(criteria, title, body_md)
            time.sleep(SLEEP_BETWEEN_CALLS)
            print(f"    score={score:.2f} ({reason[:80]})")

            if score >= SCORE_THRESHOLD:
                bullets = make_intro(title, body_md)
                time.sleep(SLEEP_BETWEEN_CALLS)
                notify_slack(title, link, score, bullets)
                notified += 1

            mark_entry(state, entry, score=round(score, 3))
    except RateLimited as e:
        # レート制限で打ち切り。処理済み分は保存し、残りは次回に回す
        print(f"レート制限のため今回はここまで: {e}", file=sys.stderr)
    finally:
        save_state(state)

    print(f"完了: {notified} 件を通知しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
