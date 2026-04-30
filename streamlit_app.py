"""
╔══════════════════════════════════════════════════════════╗
║                    WEALTHPILOT v4.0                      ║
║         Tableau de bord patrimonial personnel            ║
╠══════════════════════════════════════════════════════════╣
║  ÉTAPE 1 -- Moteur de données passif (yfinance)           ║
║  ÉTAPE 2 -- Moteur de rééquilibrage intelligent           ║
║  ÉTAPE 3 -- Whale Watchdog (Whale Alert API)              ║
║  ÉTAPE 4 -- Notifications Telegram + Email                ║
╚══════════════════════════════════════════════════════════╝
"""

import streamlit as st
import yfinance as yf
import plotly.graph_objects as go
import pandas as pd
import requests
import smtplib
import json
from email.mime.multipart import MIMEMultipart
from email.mime.text      import MIMEText
from datetime             import datetime, timezone, timedelta
from pathlib              import Path

# ─────────────────────────────────────────────────────────────
# CONFIGURATION DE LA PAGE
# ─────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="WealthPilot",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ─────────────────────────────────────────────────────────────
# VOTRE PORTEFEUILLE
# ─────────────────────────────────────────────────────────────
MY_ASSETS = {
    "CW8.PA":  {"qty": 100,  "label": "ETF World (CW8)", "cat": "ETF",    "currency": "EUR"},
    "BTC-USD": {"qty": 0.5,  "label": "Bitcoin",          "cat": "Crypto", "currency": "USD"},
    "ETH-USD": {"qty": 2.0,  "label": "Ethereum",         "cat": "Crypto", "currency": "USD"},
    "GC=F":    {"qty": 50,   "label": "Or physique",       "cat": "Or",     "currency": "USD", "unit": "grams"},
}

# ─────────────────────────────────────────────────────────────
# ALLOCATION CIBLE
# ─────────────────────────────────────────────────────────────
TARGET_ALLOCATION  = {"ETF": 50.0, "Crypto": 20.0, "Or": 30.0}
DRIFT_THRESHOLD    = 5.0
FALLBACK_EURUSD    = 1.085

# ─────────────────────────────────────────────────────────────
# WHALE WATCHDOG
# ─────────────────────────────────────────────────────────────
WHALE_MIN_USD      = 1_000_000
WHALE_LOOKBACK_H   = 24
WHALE_SYMBOLS      = ["btc", "eth", "usdt", "usdc"]
WHALE_ALERT_LEVELS = {"CRITIQUE": 50_000_000, "MAJEUR": 10_000_000, "NOTABLE": 1_000_000}

# ─────────────────────────────────────────────────────────────
# NOTIFICATIONS -- ÉTAPE 4
# ─────────────────────────────────────────────────────────────
# Tous les secrets sont dans .streamlit/secrets.toml
# Ne mettez JAMAIS de vraies valeurs ici dans le code.
#
# Structure attendue dans secrets.toml :
#
# [telegram]
# bot_token  = "123456:ABC-..."    # Token du bot BotFather
# chat_id    = "123456789"         # Votre chat_id perso
#
# [email]
# smtp_host  = "smtp.gmail.com"
# smtp_port  = 587
# sender     = "monbot@gmail.com"
# password   = "app_password_gmail"  # Mot de passe d'application Gmail
# recipient  = "moi@email.com"
#
# [api_keys]
# whale_alert = "votre_clé_whale_alert"

# Fichier local de log des notifications envoyées (évite les doublons)
NOTIF_LOG_PATH = Path(".wealthpilot_notif_log.json")

# Délai minimum entre deux notifications du même type (minutes)
NOTIF_COOLDOWN_MIN = {
    "drift":       60,    # Rééquilibrage : max 1 alerte/heure
    "whale_crit":  15,    # Baleine critique : max 1 alerte/15 min
    "whale_maj":   30,    # Baleine majeure : max 1 alerte/30 min
    "price_alert": 120,   # Alerte de prix : max 1 alerte/2h
}

# ─────────────────────────────────────────────────────────────
# COULEURS & ICÔNES
# ─────────────────────────────────────────────────────────────
CAT_COLORS = {"ETF": "#4CC9F0", "Crypto": "#F72585", "Or": "#FFD166"}
CAT_ICONS  = {"ETF": "📈", "Crypto": "₿", "Or": "🥇"}

WHALE_TYPE_ICONS  = {
    "transfer": "↔️", "exchange_deposit": "📥", "exchange_withdrawal": "📤",
    "mint": "🏭", "burn": "🔥", "unknown": "❓",
}
WHALE_TYPE_LABELS = {
    "transfer": "Transfert", "exchange_deposit": "Dépôt Exchange",
    "exchange_withdrawal": "Retrait Exchange", "mint": "Mint (création)",
    "burn": "Burn (destruction)", "unknown": "Inconnu",
}


# ═════════════════════════════════════════════════════════════
#  MOTEUR DE NOTIFICATIONS  (ÉTAPE 4)
# ═════════════════════════════════════════════════════════════

# ── Gestion du log anti-doublon ──────────────────────────────

def _load_notif_log() -> dict:
    """Charge le journal des notifications envoyées (fichier JSON local)."""
    try:
        if NOTIF_LOG_PATH.exists():
            return json.loads(NOTIF_LOG_PATH.read_text())
    except Exception:
        pass
    return {}


def _save_notif_log(log: dict):
    """Sauvegarde le journal. Nettoie les entrées vieilles de + 24h."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    log    = {k: v for k, v in log.items() if v > cutoff}
    try:
        NOTIF_LOG_PATH.write_text(json.dumps(log))
    except Exception:
        pass


def _can_notify(event_key: str, notif_type: str) -> bool:
    """
    Vérifie si on peut envoyer une notification pour cet événement.
    Retourne False si une notification identique a déjà été envoyée
    dans la fenêtre de cooldown → évite le spam dans votre téléphone.

    Impact sur votre gestion :
    Sans ce garde-fou, un drift persistant déclencherait une alerte
    à chaque rechargement de page. Avec le cooldown, vous recevez
    un maximum de 1 alerte par heure pour le rééquilibrage.
    """
    if st.session_state.get("_bypass_cooldown"):
        log = _load_notif_log()
        log[f"{notif_type}:{event_key}"] = datetime.now(timezone.utc).isoformat()
        _save_notif_log(log)
        return True

    log     = _load_notif_log()
    key     = f"{notif_type}:{event_key}"
    cooldown = NOTIF_COOLDOWN_MIN.get(notif_type, 60)

    if key in log:
        last_sent = datetime.fromisoformat(log[key])
        elapsed   = (datetime.now(timezone.utc) - last_sent).total_seconds() / 60
        if elapsed < cooldown:
            return False

    log[key] = datetime.now(timezone.utc).isoformat()
    _save_notif_log(log)
    return True


# ── Canal Telegram ────────────────────────────────────────────

def _get_telegram_config() -> dict | None:
    """Récupère token + chat_id depuis st.secrets. Retourne None si absent."""
    try:
        return {
            "token":   st.secrets["telegram"]["bot_token"],
            "chat_id": st.secrets["telegram"]["chat_id"],
        }
    except Exception:
        return None


def send_telegram(message: str, parse_mode: str = "HTML") -> dict:
    """
    Envoie un message Telegram via l'API Bot.

    Le format HTML permet d'utiliser <b>gras</b>, <i>italique</i>
    et <code>monospace</code> pour des messages clairs sur mobile.

    Retourne {"ok": True/False, "error": str|None}
    """
    cfg = _get_telegram_config()
    if cfg is None:
        return {"ok": False, "error": "Clé Telegram absente (secrets.toml)"}

    try:
        url  = f"https://api.telegram.org/bot{cfg['token']}/sendMessage"
        resp = requests.post(url, json={
            "chat_id":    cfg["chat_id"],
            "text":       message,
            "parse_mode": parse_mode,
        }, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return {"ok": True, "error": None}
        return {"ok": False, "error": data.get("description", "Erreur inconnue")}
    except requests.exceptions.Timeout:
        return {"ok": False, "error": "Timeout Telegram"}
    except requests.exceptions.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Canal Email ───────────────────────────────────────────────

def _get_email_config() -> dict | None:
    """Récupère la config SMTP depuis st.secrets."""
    try:
        return {
            "host":      st.secrets["email"]["smtp_host"],
            "port":      int(st.secrets["email"]["smtp_port"]),
            "sender":    st.secrets["email"]["sender"],
            "password":  st.secrets["email"]["password"],
            "recipient": st.secrets["email"]["recipient"],
        }
    except Exception:
        return None


def send_email(subject: str, html_body: str) -> dict:
    """
    Envoie un email HTML via SMTP (compatible Gmail, Outlook, OVH…).
    Pour Gmail : activez les 'mots de passe d'application' dans votre compte.
    Le mot de passe d'application est différent de votre mot de passe Gmail normal.

    Retourne {"ok": True/False, "error": str|None}
    """
    cfg = _get_email_config()
    if cfg is None:
        return {"ok": False, "error": "Config email absente (secrets.toml)"}

    try:
        msg                    = MIMEMultipart("alternative")
        msg["Subject"]         = subject
        msg["From"]            = f"WealthPilot ⚡ <{cfg['sender']}>"
        msg["To"]              = cfg["recipient"]
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.login(cfg["sender"], cfg["password"])
            smtp.sendmail(cfg["sender"], cfg["recipient"], msg.as_string())

        return {"ok": True, "error": None}
    except smtplib.SMTPAuthenticationError:
        return {"ok": False, "error": "Authentification SMTP échouée -- vérifiez votre mot de passe d'application"}
    except smtplib.SMTPException as e:
        return {"ok": False, "error": f"Erreur SMTP : {e}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Templates de messages ─────────────────────────────────────

def _tg_drift_alert(orders: list[dict], total_eur: float) -> str:
    """Message Telegram pour alerte de rééquilibrage."""
    now   = datetime.now().strftime("%d/%m %H:%M")
    lines = []
    for o in orders:
        icon = "🔴" if o["action"] == "VENDRE" else "🟢"
        lines.append(f"  {icon} <b>{o['action']}</b> {o['amount_eur']:,.0f} € de <b>{o['cat']}</b> ({o['drift']:+.1f}%)")

    orders_text = "\n".join(lines)
    return (
        f"⚖️ <b>WealthPilot -- Rééquilibrage Requis</b>\n"
        f"<i>{now}</i>\n\n"
        f"Votre portefeuille ({total_eur:,.0f} €) a dérivé au-delà du seuil de {DRIFT_THRESHOLD:.0f}%.\n\n"
        f"<b>Ordres suggérés :</b>\n{orders_text}\n\n"
        f"<i>💡 Vérifiez les frais de courtage avant d'agir.</i>"
    )


def _tg_whale_alert(tx: dict) -> str:
    """Message Telegram pour alerte baleine critique."""
    now      = datetime.now().strftime("%d/%m %H:%M")
    sym      = tx.get("symbol", "?").upper()
    usd      = tx.get("amount_usd", 0)
    ttype    = tx.get("transaction_type", "unknown")
    from_own = tx.get("from", {}).get("owner", "Inconnu")
    to_own   = tx.get("to",   {}).get("owner", "Inconnu")
    signal   = tx.get("signal", "◎ NEUTRE")
    lbl      = WHALE_TYPE_LABELS.get(ttype, ttype)
    icon     = WHALE_TYPE_ICONS.get(ttype, "❓")

    return (
        f"🐋 <b>WealthPilot -- Baleine Détectée</b>\n"
        f"<i>{now}</i>\n\n"
        f"{icon} <b>{lbl}</b> -- <b>{sym}</b>\n"
        f"💰 Montant : <code>{_fmt_usd(usd)}</code>\n"
        f"📤 De : {from_own}\n"
        f"📥 Vers : {to_own}\n\n"
        f"Signal : <b>{signal}</b>\n\n"
        f"<i>💡 Un dépôt exchange massif précède souvent une pression vendeuse.</i>"
    )


def _tg_price_alert(ticker: str, label: str, price_eur: float,
                    change_pct: float, threshold_pct: float) -> str:
    """Message Telegram pour alerte de variation de prix."""
    now  = datetime.now().strftime("%d/%m %H:%M")
    icon = "📈" if change_pct > 0 else "📉"
    return (
        f"{icon} <b>WealthPilot -- Alerte Prix</b>\n"
        f"<i>{now}</i>\n\n"
        f"<b>{label}</b> ({ticker}) a varié de <b>{change_pct:+.2f}%</b>\n"
        f"Prix actuel : <code>{price_eur:,.2f} €</code>\n\n"
        f"<i>Seuil configuré : ± {threshold_pct:.0f}%</i>"
    )


def _email_html_body(title: str, content_html: str, color: str = "#4CC9F0") -> str:
    """Génère un email HTML complet avec le style WealthPilot."""
    return f"""
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body      {{ font-family: 'Helvetica Neue', Arial, sans-serif;
                 background:#0a0c10; color:#e8eaf0; margin:0; padding:20px; }}
    .container{{ max-width:560px; margin:0 auto; }}
    .header   {{ border-left:4px solid {color}; padding:16px 20px;
                 background:#11141a; border-radius:8px; margin-bottom:20px; }}
    .logo     {{ font-family:monospace; font-size:0.75rem; color:{color};
                 letter-spacing:4px; text-transform:uppercase; margin-bottom:6px; }}
    .title    {{ font-size:1.2rem; font-weight:700; color:#e8eaf0; }}
    .content  {{ background:#11141a; border-radius:8px; padding:20px;
                 border:1px solid #1e2330; line-height:1.8; }}
    .footer   {{ font-size:0.7rem; color:#3a4055; margin-top:16px; text-align:center; }}
    .tag      {{ display:inline-block; padding:2px 8px; border-radius:10px;
                 font-size:0.7rem; letter-spacing:1px; font-weight:700; }}
    .sell     {{ background:rgba(239,71,111,.15); color:#ef476f; }}
    .buy      {{ background:rgba(6,214,160,.15);  color:#06d6a0; }}
    .amount   {{ font-family:monospace; font-size:1rem; font-weight:700; }}
    hr        {{ border:none; border-top:1px solid #1e2330; margin:16px 0; }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div class="logo">WealthPilot ⚡</div>
      <div class="title">{title}</div>
    </div>
    <div class="content">{content_html}</div>
    <div class="footer">
      Généré le {datetime.now().strftime('%d/%m/%Y à %H:%M')} · WealthPilot v4.0<br>
      Ce message est informatif. Vérifiez vos frais avant toute transaction.
    </div>
  </div>
</body>
</html>
"""


def _email_drift_content(orders: list[dict], total_eur: float, rb: dict) -> str:
    by_cat = rb["by_cat"]
    rows   = ""
    for _, r in by_cat.iterrows():
        sign = "+" if r["drift"] >= 0 else ""
        rows += f"""
        <tr>
          <td style="padding:8px;color:#8892a4">{CAT_ICONS[r['cat']]} {r['cat']}</td>
          <td style="padding:8px;font-family:monospace">{r['alloc_real']:.1f}%</td>
          <td style="padding:8px;font-family:monospace;color:#4a5066">{r['alloc_target']:.0f}%</td>
          <td style="padding:8px;font-family:monospace;
              color:{'#ef476f' if r['drift']>0 else '#06d6a0'}">{sign}{r['drift']:.1f}%</td>
        </tr>"""

    orders_html = ""
    for o in orders:
        cls  = "sell" if o["action"] == "VENDRE" else "buy"
        icon = "↓" if o["action"] == "VENDRE" else "↑"
        orders_html += f"""
        <div style="margin:10px 0;padding:12px 16px;background:#0d1018;border-radius:8px;
                    border-left:3px solid {'#ef476f' if o['action']=='VENDRE' else '#06d6a0'}">
          <span class="tag {cls}">{icon} {o['action']}</span>
          <span class="amount" style="margin-left:12px">{o['amount_eur']:,.0f} €</span>
          <span style="color:#4a5066;font-size:0.85rem;margin-left:8px">
            de {o['cat']} (dérive {o['drift']:+.1f}%)
          </span>
        </div>"""

    return f"""
    <p>Votre portefeuille de <strong>{total_eur:,.0f} €</strong> a dérivé
    au-delà du seuil de tolérance de <strong>{DRIFT_THRESHOLD:.0f}%</strong>.</p>
    <hr>
    <p style="font-size:0.75rem;letter-spacing:2px;color:#4a5066;text-transform:uppercase">
        État de l'allocation</p>
    <table width="100%" style="border-collapse:collapse;font-size:0.85rem">
      <tr style="color:#4a5066;font-size:0.7rem;text-transform:uppercase">
        <th style="padding:8px;text-align:left">Actif</th>
        <th style="padding:8px;text-align:left">Réel</th>
        <th style="padding:8px;text-align:left">Cible</th>
        <th style="padding:8px;text-align:left">Écart</th>
      </tr>
      {rows}
    </table>
    <hr>
    <p style="font-size:0.75rem;letter-spacing:2px;color:#4a5066;text-transform:uppercase">
        Ordres suggérés</p>
    {orders_html}
    <p style="font-size:0.75rem;color:#3a4055;margin-top:16px">
        💡 Vérifiez les frais de courtage avant d'exécuter. Ces ordres sont calculés
        pour ramener chaque classe d'actif à son allocation cible.
    </p>"""


def _email_whale_content(tx: dict) -> str:
    sym      = tx.get("symbol", "?").upper()
    usd      = tx.get("amount_usd", 0)
    ttype    = tx.get("transaction_type", "unknown")
    from_own = tx.get("from", {}).get("owner", "Inconnu")
    to_own   = tx.get("to",   {}).get("owner", "Inconnu")
    signal   = tx.get("signal", "◎ NEUTRE")
    sig_col  = tx.get("signal_color", "#8892a4")
    lbl      = WHALE_TYPE_LABELS.get(ttype, ttype)

    return f"""
    <p>Une transaction de baleine de niveau <strong>{tx.get('level','?')}</strong>
    vient d'être détectée.</p>
    <hr>
    <table width="100%" style="font-size:0.85rem">
      <tr><td style="color:#4a5066;padding:6px 0">Type</td>
          <td style="font-family:monospace">{lbl}</td></tr>
      <tr><td style="color:#4a5066;padding:6px 0">Crypto</td>
          <td style="font-family:monospace">{sym}</td></tr>
      <tr><td style="color:#4a5066;padding:6px 0">Montant</td>
          <td style="font-family:monospace;font-size:1.1rem;font-weight:700">{_fmt_usd(usd)}</td></tr>
      <tr><td style="color:#4a5066;padding:6px 0">De</td>
          <td>{from_own}</td></tr>
      <tr><td style="color:#4a5066;padding:6px 0">Vers</td>
          <td>{to_own}</td></tr>
    </table>
    <hr>
    <div style="padding:12px 16px;background:#0d1018;border-radius:8px;
                border-left:3px solid {sig_col}">
      <strong style="color:{sig_col}">Signal : {signal}</strong>
    </div>
    <p style="font-size:0.75rem;color:#3a4055;margin-top:16px">
      💡 Un dépôt exchange massif en BTC/ETH précède souvent une pression vendeuse
      à court terme. Un retrait vers cold wallet est généralement un signal d'accumulation.
    </p>"""


# ── Orchestrateur de notifications ───────────────────────────

def notify(channels: list[str], tg_msg: str, email_subject: str,
           email_html: str, event_key: str, notif_type: str) -> list[dict]:
    """
    Envoie une notification sur les canaux demandés (["telegram"], ["email"] ou les deux).
    Respecte le cooldown anti-spam.
    Retourne la liste des résultats par canal.
    """
    if not _can_notify(event_key, notif_type):
        return [{"channel": "cooldown", "ok": True,
                 "error": f"Cooldown actif ({NOTIF_COOLDOWN_MIN[notif_type]} min)"}]

    results = []
    if "telegram" in channels:
        r = send_telegram(tg_msg)
        results.append({"channel": "Telegram", **r})

    if "email" in channels:
        r = send_email(email_subject, email_html)
        results.append({"channel": "Email", **r})

    return results


def fire_drift_alert(rb: dict, channels: list[str]) -> list[dict]:
    """Déclenche l'alerte de rééquilibrage si les ordres existent."""
    orders = rb["orders"]
    total  = rb["total"]
    if not orders:
        return []
    key = "drift_" + "_".join(sorted(o["cat"] for o in orders))
    return notify(
        channels  = channels,
        tg_msg    = _tg_drift_alert(orders, total),
        email_subject = f"⚖️ WealthPilot -- Rééquilibrage requis ({total:,.0f} €)",
        email_html = _email_html_body(
            "Rééquilibrage Requis",
            _email_drift_content(orders, total, rb),
            color="#ef476f",
        ),
        event_key   = key,
        notif_type  = "drift",
    )


def fire_whale_alert(tx: dict, channels: list[str]) -> list[dict]:
    """Déclenche l'alerte baleine pour une transaction critique ou majeure."""
    level    = tx.get("level", "NOTABLE")
    ntype    = "whale_crit" if level == "CRITIQUE" else "whale_maj"
    ts       = tx.get("timestamp", 0)
    sym      = tx.get("symbol", "?")
    key      = f"{sym}_{ts}"
    enriched = classify_whale(tx)

    return notify(
        channels = channels,
        tg_msg   = _tg_whale_alert(enriched),
        email_subject = f"🐋 WealthPilot -- Baleine {level} détectée ({sym.upper()})",
        email_html = _email_html_body(
            f"Baleine {level} -- {sym.upper()}",
            _email_whale_content(enriched),
            color="#ef476f" if level == "CRITIQUE" else "#FFD166",
        ),
        event_key  = key,
        notif_type = ntype,
    )


def fire_price_alert(row: pd.Series, threshold_pct: float, channels: list[str]) -> list[dict]:
    """Déclenche l'alerte si la variation de prix dépasse le seuil."""
    if abs(row["change_pct"]) < threshold_pct:
        return []
    key = f"price_{row['ticker']}_{datetime.now().strftime('%Y%m%d%H')}"
    return notify(
        channels = channels,
        tg_msg   = _tg_price_alert(row["ticker"], row["label"],
                                   row["price_eur"], row["change_pct"], threshold_pct),
        email_subject = f"{'📈' if row['change_pct']>0 else '📉'} WealthPilot -- {row['label']} {row['change_pct']:+.1f}%",
        email_html = _email_html_body(
            f"Alerte Prix : {row['label']}",
            f"""<p><strong>{row['label']}</strong> ({row['ticker']}) a varié de
            <strong style="color:{'#06d6a0' if row['change_pct']>0 else '#ef476f'}">
            {row['change_pct']:+.2f}%</strong> aujourd'hui.</p>
            <p>Prix actuel : <span style="font-family:monospace;font-size:1.1rem">
            {row['price_eur']:,.2f} €</span></p>
            <hr>
            <p style="font-size:0.75rem;color:#3a4055">Seuil configuré : ± {threshold_pct:.0f}%</p>""",
            color="#06d6a0" if row["change_pct"] > 0 else "#ef476f",
        ),
        event_key  = key,
        notif_type = "price_alert",
    )


# ═════════════════════════════════════════════════════════════
#  MOTEUR DE DONNÉES  (ÉTAPE 1)
# ═════════════════════════════════════════════════════════════

@st.cache_data(ttl=300)
def get_exchange_rate_eurusd() -> float:
    try:
        data = yf.Ticker("EURUSD=X").history(period="1d", interval="1m")
        if not data.empty:
            return float(data["Close"].iloc[-1])
    except Exception as e:
        st.warning(f"⚠️ EUR/USD indisponible -- fallback {FALLBACK_EURUSD}. ({e})")
    return FALLBACK_EURUSD


@st.cache_data(ttl=300)
def get_price(ticker_symbol: str) -> dict:
    try:
        info  = yf.Ticker(ticker_symbol).fast_info
        price = float(info.last_price)
        prev  = float(info.previous_close) if info.previous_close else price
        return {"price": price, "change_pct": (price - prev) / prev * 100 if prev else 0.0}
    except Exception:
        try:
            hist = yf.Ticker(ticker_symbol).history(period="2d")
            if len(hist) >= 2:
                p, pp = float(hist["Close"].iloc[-1]), float(hist["Close"].iloc[-2])
                return {"price": p, "change_pct": (p - pp) / pp * 100}
        except Exception:
            pass
        return {"price": 0.0, "change_pct": 0.0}


@st.cache_data(ttl=600)
def get_history(ticker_symbol: str, period: str = "6mo") -> pd.DataFrame:
    try:
        hist = yf.Ticker(ticker_symbol).history(period=period)
        hist.index = pd.to_datetime(hist.index)
        return hist[["Close"]]
    except Exception:
        return pd.DataFrame()


def compute_portfolio(eurusd_rate: float) -> pd.DataFrame:
    TROY_OZ_TO_GRAM = 31.1035
    rows = []
    for ticker, meta in MY_ASSETS.items():
        price_data = get_price(ticker)
        price_native = price_data["price"]
        if meta.get("unit") == "grams":
            price_eur = (price_native / TROY_OZ_TO_GRAM) / eurusd_rate
        elif meta["currency"] == "USD":
            price_eur = price_native / eurusd_rate
        else:
            price_eur = price_native
        rows.append({
            "ticker":       ticker, "label":    meta["label"],
            "cat":          meta["cat"],        "qty":     meta["qty"],
            "price_native": price_native,       "price_eur": price_eur,
            "value_eur":    price_eur * meta["qty"],
            "change_pct":   price_data["change_pct"], "currency": meta["currency"],
        })
    return pd.DataFrame(rows)


# ═════════════════════════════════════════════════════════════
#  MOTEUR DE RÉÉQUILIBRAGE  (ÉTAPE 2)
# ═════════════════════════════════════════════════════════════

def calculate_rebalancing(df: pd.DataFrame) -> dict:
    total = df["value_eur"].sum()
    if total == 0:
        return {"by_cat": pd.DataFrame(), "orders": [], "needs_rebal": False, "total": 0}
    by_cat = df.groupby("cat")["value_eur"].sum().reset_index()
    by_cat.columns = ["cat", "value_eur"]
    for cat in TARGET_ALLOCATION:
        if cat not in by_cat["cat"].values:
            by_cat = pd.concat([by_cat, pd.DataFrame([{"cat": cat, "value_eur": 0.0}])], ignore_index=True)
    by_cat["alloc_real"]   = by_cat["value_eur"] / total * 100
    by_cat["alloc_target"] = by_cat["cat"].map(TARGET_ALLOCATION).fillna(0.0)
    by_cat["drift"]        = by_cat["alloc_real"] - by_cat["alloc_target"]
    by_cat["value_target"] = by_cat["alloc_target"] / 100 * total
    by_cat["delta_eur"]    = by_cat["value_eur"] - by_cat["value_target"]
    by_cat["needs_action"] = by_cat["drift"].abs() > DRIFT_THRESHOLD
    by_cat = by_cat.sort_values("cat").reset_index(drop=True)
    needs_rebal = bool(by_cat["needs_action"].any())
    orders = []
    for _, row in by_cat.iterrows():
        if abs(row["delta_eur"]) > (DRIFT_THRESHOLD / 100 * total):
            orders.append({"action": "VENDRE" if row["delta_eur"] > 0 else "ACHETER",
                           "cat": row["cat"], "amount_eur": abs(row["delta_eur"]), "drift": row["drift"]})
    return {"by_cat": by_cat, "orders": orders, "needs_rebal": needs_rebal, "total": total}


# ═════════════════════════════════════════════════════════════
#  WHALE WATCHDOG  (ÉTAPE 3)
# ═════════════════════════════════════════════════════════════

def _get_whale_api_key() -> str | None:
    try:
        return st.secrets["api_keys"]["whale_alert"]
    except Exception:
        return None


def _generate_demo_whales() -> list[dict]:
    now = int(datetime.now(timezone.utc).timestamp())
    return [
        {"timestamp": now-600,   "blockchain":"bitcoin",  "symbol":"btc",  "transaction_type":"transfer",
         "amount":1250.5, "amount_usd":112_000_000,
         "from":{"owner_type":"unknown","owner":"Unknown wallet"}, "to":{"owner_type":"exchange","owner":"Binance"}},
        {"timestamp": now-1800,  "blockchain":"ethereum", "symbol":"eth",  "transaction_type":"exchange_deposit",
         "amount":18_000, "amount_usd":54_000_000,
         "from":{"owner_type":"unknown","owner":"Whale wallet"}, "to":{"owner_type":"exchange","owner":"Coinbase"}},
        {"timestamp": now-3600,  "blockchain":"ethereum", "symbol":"usdt", "transaction_type":"transfer",
         "amount":30_000_000, "amount_usd":30_000_000,
         "from":{"owner_type":"exchange","owner":"Kraken"}, "to":{"owner_type":"unknown","owner":"Unknown wallet"}},
        {"timestamp": now-7200,  "blockchain":"bitcoin",  "symbol":"btc",  "transaction_type":"exchange_withdrawal",
         "amount":420.0, "amount_usd":37_800_000,
         "from":{"owner_type":"exchange","owner":"Binance"}, "to":{"owner_type":"unknown","owner":"Cold wallet"}},
        {"timestamp": now-10800, "blockchain":"ethereum", "symbol":"eth",  "transaction_type":"transfer",
         "amount":5_500, "amount_usd":16_500_000,
         "from":{"owner_type":"unknown","owner":"Fund wallet"}, "to":{"owner_type":"unknown","owner":"DeFi protocol"}},
        {"timestamp": now-14400, "blockchain":"bitcoin",  "symbol":"btc",  "transaction_type":"exchange_deposit",
         "amount":85.0, "amount_usd":7_650_000,
         "from":{"owner_type":"unknown","owner":"Unknown wallet"}, "to":{"owner_type":"exchange","owner":"OKX"}},
        {"timestamp": now-21600, "blockchain":"ethereum", "symbol":"usdc", "transaction_type":"mint",
         "amount":50_000_000, "amount_usd":50_000_000,
         "from":{"owner_type":"unknown","owner":"Circle"}, "to":{"owner_type":"unknown","owner":"Circle reserve"}},
        {"timestamp": now-43200, "blockchain":"bitcoin",  "symbol":"btc",  "transaction_type":"transfer",
         "amount":210.0, "amount_usd":18_900_000,
         "from":{"owner_type":"unknown","owner":"Unknown"}, "to":{"owner_type":"unknown","owner":"Unknown"}},
    ]


@st.cache_data(ttl=120)
def fetch_whale_transactions(api_key: str | None, min_usd: int, lookback_h: int) -> dict:
    if api_key is None:
        return {"transactions": _generate_demo_whales(), "demo": True, "error": None}
    try:
        start  = int((datetime.now(timezone.utc) - timedelta(hours=lookback_h)).timestamp())
        url    = "https://api.whale-alert.io/v1/transactions"
        params = {"api_key": api_key, "min_value": min_usd, "start": start,
                  "limit": 100, "currency": ",".join(WHALE_SYMBOLS)}
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("result") == "success":
            return {"transactions": data.get("transactions", []), "demo": False, "error": None}
        return {"transactions": [], "demo": False, "error": data.get("message", "Réponse inattendue")}
    except requests.exceptions.Timeout:
        return {"transactions": [], "demo": False, "error": "Timeout"}
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code
        return {"transactions": [], "demo": False,
                "error": "Clé API invalide (401)" if code == 401 else f"HTTP {code}"}
    except Exception as e:
        return {"transactions": [], "demo": False, "error": str(e)}


def classify_whale(tx: dict) -> dict:
    usd, ttype = tx.get("amount_usd", 0), tx.get("transaction_type", "unknown")
    sym        = tx.get("symbol", "").upper()
    level      = "CRITIQUE" if usd >= WHALE_ALERT_LEVELS["CRITIQUE"] else \
                 "MAJEUR"   if usd >= WHALE_ALERT_LEVELS["MAJEUR"]   else "NOTABLE"
    level_color = {"CRITIQUE": "#ef476f", "MAJEUR": "#FFD166", "NOTABLE": "#4CC9F0"}[level]
    from_type  = tx.get("from", {}).get("owner_type", "unknown")
    to_type    = tx.get("to",   {}).get("owner_type", "unknown")
    if ttype == "exchange_deposit" and sym in ["BTC","ETH"]:
        signal, sig_col = "⚠️ PRESSION VENTE",  "#ef476f"
    elif ttype == "exchange_withdrawal" and sym in ["BTC","ETH"]:
        signal, sig_col = "✅ ACCUMULATION",     "#06d6a0"
    elif ttype == "mint":
        signal, sig_col = "💧 LIQUIDITÉ",        "#4CC9F0"
    elif ttype == "burn":
        signal, sig_col = "🔥 DÉFLATION",        "#FFD166"
    elif from_type == "exchange" and to_type == "unknown":
        signal, sig_col = "✅ SORTIE EXCHANGE",  "#06d6a0"
    elif from_type == "unknown" and to_type == "exchange":
        signal, sig_col = "⚠️ ENTRÉE EXCHANGE", "#FFD166"
    else:
        signal, sig_col = "◎ NEUTRE",            "#4a5066"
    return {**tx, "level": level, "level_color": level_color,
            "signal": signal, "signal_color": sig_col}


def compute_whale_stats(txs: list[dict]) -> dict:
    if not txs:
        return {}
    df  = pd.DataFrame(txs)
    df["dt"]  = pd.to_datetime(df["timestamp"], unit="s", utc=True)
    df["usd"] = pd.to_numeric(df["amount_usd"], errors="coerce").fillna(0)
    by_sym    = df.groupby("symbol")["usd"].sum().sort_values(ascending=False)
    by_type   = df.groupby("transaction_type")["usd"].sum().sort_values(ascending=False)
    dep_vol   = df[df["transaction_type"] == "exchange_deposit"]["usd"].sum()
    with_vol  = df[df["transaction_type"] == "exchange_withdrawal"]["usd"].sum()
    sentiment = with_vol / (dep_vol + with_vol) * 100 if (dep_vol + with_vol) > 0 else 50.0
    df["hour"] = df["dt"].dt.floor("h")
    timeline   = df.groupby("hour")["usd"].sum().reset_index()
    timeline.columns = ["hour", "volume_usd"]
    return {"total_volume_usd": df["usd"].sum(), "count": len(df), "by_symbol": by_sym,
            "by_type": by_type, "sentiment_score": sentiment,
            "deposit_vol": dep_vol, "withdrawal_vol": with_vol, "timeline": timeline, "df": df}


# ═════════════════════════════════════════════════════════════
#  CSS GLOBAL
# ═════════════════════════════════════════════════════════════

def inject_css():
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Space+Mono:wght@400;700&family=DM+Sans:wght@300;400;500;700&display=swap');
    html,body,[class*="css"]{font-family:'DM Sans',sans-serif;}
    .stApp{background:#0a0c10;}
    .wp-header{display:flex;align-items:baseline;gap:12px;margin-bottom:8px;}
    .wp-logo{font-family:'Space Mono',monospace;font-size:1.1rem;color:#4CC9F0;letter-spacing:4px;text-transform:uppercase;}
    .wp-version{font-size:0.65rem;color:#3a3f4b;letter-spacing:2px;}
    .metric-card{background:#11141a;border:1px solid #1e2330;border-radius:12px;padding:16px 18px;
        position:relative;overflow:hidden;transition:border-color 0.2s;margin-bottom:8px;}
    .metric-card:hover{border-color:#2a3045;}
    .metric-card::before{content:'';position:absolute;top:0;left:0;right:0;height:2px;border-radius:2px 2px 0 0;}
    .metric-card.etf::before{background:#4CC9F0;}
    .metric-card.crypto::before{background:#F72585;}
    .metric-card.or::before{background:#FFD166;}
    .metric-cat{font-size:0.6rem;letter-spacing:3px;text-transform:uppercase;color:#4a5066;margin-bottom:6px;}
    .metric-label{font-size:0.82rem;color:#8892a4;margin-bottom:4px;}
    .metric-value{font-family:'Space Mono',monospace;font-size:1.35rem;font-weight:700;color:#e8eaf0;}
    .metric-change{font-size:0.75rem;margin-top:4px;font-family:'Space Mono',monospace;}
    .metric-change.pos{color:#06d6a0;} .metric-change.neg{color:#ef476f;} .metric-change.neu{color:#4a5066;}
    .cat-badge{display:inline-block;font-size:0.58rem;letter-spacing:2px;padding:2px 7px;
        border-radius:20px;text-transform:uppercase;font-weight:700;margin-bottom:7px;}
    .badge-ETF{background:rgba(76,201,240,.12);color:#4CC9F0;border:1px solid rgba(76,201,240,.25);}
    .badge-Crypto{background:rgba(247,37,133,.12);color:#F72585;border:1px solid rgba(247,37,133,.25);}
    .badge-Or{background:rgba(255,209,102,.12);color:#FFD166;border:1px solid rgba(255,209,102,.25);}
    .stTabs [data-baseweb="tab-list"]{gap:4px;background:transparent;border-bottom:1px solid #1e2330;}
    .stTabs [data-baseweb="tab"]{background:transparent;border:none;color:#4a5066;
        font-family:'DM Sans',sans-serif;font-size:0.85rem;padding:10px 20px;border-radius:8px 8px 0 0;}
    .stTabs [aria-selected="true"]{background:#11141a;color:#e8eaf0 !important;border-bottom:2px solid #4CC9F0;}
    .wp-divider{border:none;border-top:1px solid #1e2330;margin:22px 0;}
    .section-title{font-size:0.68rem;letter-spacing:4px;text-transform:uppercase;color:#4a5066;margin-bottom:14px;}
    .total-patrimoine{font-family:'Space Mono',monospace;font-size:2.5rem;font-weight:700;color:#e8eaf0;letter-spacing:-1px;}
    .total-label{font-size:0.72rem;letter-spacing:3px;text-transform:uppercase;color:#4a5066;}
    .wp-timestamp{font-family:'Space Mono',monospace;font-size:0.63rem;color:#2a3045;text-align:right;}
    .rebal-card{background:#11141a;border-radius:10px;padding:16px 20px;border:1px solid #1e2330;margin-bottom:10px;}
    .rebal-card.ok{border-left:3px solid #06d6a0;} .rebal-card.warn{border-left:3px solid #FFD166;} .rebal-card.danger{border-left:3px solid #ef476f;}
    .order-card{background:#0d1018;border-radius:10px;padding:14px 18px;border:1px solid #1e2330;margin-bottom:8px;}
    .order-sell{border-left:3px solid #ef476f;} .order-buy{border-left:3px solid #06d6a0;}
    .order-action{font-family:'Space Mono',monospace;font-size:0.68rem;letter-spacing:3px;text-transform:uppercase;}
    .order-amount{font-family:'Space Mono',monospace;font-size:1.25rem;font-weight:700;color:#e8eaf0;}
    .status-ok{color:#06d6a0;font-size:0.75rem;} .status-warn{color:#FFD166;font-size:0.75rem;} .status-err{color:#ef476f;font-size:0.75rem;}
    .drift-bar-bg{background:#1e2330;border-radius:4px;height:5px;margin-top:10px;}
    .drift-bar-fill{height:5px;border-radius:4px;}
    .whale-card{background:#11141a;border:1px solid #1e2330;border-radius:12px;padding:16px 20px;margin-bottom:10px;transition:border-color 0.15s;}
    .whale-card:hover{border-color:#2a3045;}
    .whale-card.critique{border-left:4px solid #ef476f;} .whale-card.majeur{border-left:4px solid #FFD166;} .whale-card.notable{border-left:4px solid #4CC9F0;}
    .whale-amount{font-family:'Space Mono',monospace;font-size:1.2rem;font-weight:700;color:#e8eaf0;}
    .whale-ts{font-family:'Space Mono',monospace;font-size:0.65rem;color:#3a4055;}
    .kpi-mini{background:#11141a;border:1px solid #1e2330;border-radius:10px;padding:14px 16px;text-align:center;}
    .kpi-mini-val{font-family:'Space Mono',monospace;font-size:1.1rem;font-weight:700;color:#e8eaf0;}
    .kpi-mini-lbl{font-size:0.62rem;letter-spacing:2px;color:#4a5066;text-transform:uppercase;margin-top:4px;}
    .placeholder-box{border:1px dashed #1e2330;border-radius:12px;padding:40px;text-align:center;color:#2a3045;font-size:0.82rem;}
    /* ── Notifications (Étape 4) ── */
    .notif-card{background:#11141a;border:1px solid #1e2330;border-radius:12px;padding:20px 24px;margin-bottom:12px;}
    .notif-card.telegram{border-top:3px solid #4CC9F0;}
    .notif-card.email{border-top:3px solid #F72585;}
    .notif-result-ok{color:#06d6a0;font-size:0.8rem;font-family:'Space Mono',monospace;}
    .notif-result-err{color:#ef476f;font-size:0.8rem;font-family:'Space Mono',monospace;}
    .notif-result-cool{color:#4a5066;font-size:0.8rem;font-family:'Space Mono',monospace;}
    .channel-badge{display:inline-block;padding:3px 10px;border-radius:20px;font-size:0.62rem;
        letter-spacing:2px;text-transform:uppercase;font-weight:700;}
    .ch-telegram{background:rgba(76,201,240,.12);color:#4CC9F0;border:1px solid rgba(76,201,240,.25);}
    .ch-email{background:rgba(247,37,133,.12);color:#F72585;border:1px solid rgba(247,37,133,.25);}
    .ch-both{background:rgba(255,209,102,.12);color:#FFD166;border:1px solid rgba(255,209,102,.25);}
    .trigger-card{background:#0d1018;border:1px solid #1e2330;border-radius:10px;padding:16px 18px;margin-bottom:10px;}
    .trigger-card.active{border-left:3px solid #06d6a0;}
    .trigger-card.inactive{border-left:3px solid #3a4055;opacity:0.6;}
    </style>
    """, unsafe_allow_html=True)


# ═════════════════════════════════════════════════════════════
#  HELPERS UI PARTAGÉS
# ═════════════════════════════════════════════════════════════

def _fmt_usd(amount: float) -> str:
    if amount >= 1_000_000_000: return f"{amount/1_000_000_000:.1f}B$"
    elif amount >= 1_000_000:   return f"{amount/1_000_000:.1f}M$"
    elif amount >= 1_000:       return f"{amount/1_000:.0f}K$"
    return f"{amount:,.0f}$"


def _time_ago(ts: int) -> str:
    delta = int(datetime.now(timezone.utc).timestamp()) - ts
    if delta < 60:    return "à l'instant"
    elif delta < 3600: return f"il y a {delta//60} min"
    elif delta < 86400: return f"il y a {delta//3600}h"
    return f"il y a {delta//86400}j"


def _render_notif_results(results: list[dict]):
    """Affiche les résultats d'envoi de notification avec feedback visuel."""
    for r in results:
        ch = r.get("channel", "?")
        if ch == "cooldown":
            st.markdown(f'<p class="notif-result-cool">⏱ {r["error"]}</p>', unsafe_allow_html=True)
        elif ch == "info":
            st.markdown(f'<p class="notif-result-cool">ℹ {r.get("error","")}</p>', unsafe_allow_html=True)
        elif r.get("ok"):
            st.markdown(f'<p class="notif-result-ok">✓ {ch} -- Envoyé avec succès</p>', unsafe_allow_html=True)
        else:
            st.markdown(f'<p class="notif-result-err">✗ {ch} -- {r.get("error","Erreur inconnue")}</p>',
                        unsafe_allow_html=True)


# ═════════════════════════════════════════════════════════════
#  COMPOSANTS UI -- DASHBOARD (ÉTAPES 1-2)
# ═════════════════════════════════════════════════════════════

def render_price_card(row: pd.Series):
    change = row["change_pct"]
    arrow  = "▲" if change > 0 else ("▼" if change < 0 else "--")
    sign   = "+" if change > 0 else ""
    cls    = "pos" if change > 0 else ("neg" if change < 0 else "neu")
    slug   = row["cat"].lower()
    price_display = f"{row['price_eur']:,.2f} €"
    if row["currency"] == "USD" and row["cat"] != "Or":
        price_display += f" <span style='color:#2a3045;font-size:0.72em'>({row['price_native']:,.0f} $)</span>"
    st.markdown(f"""
    <div class="metric-card {slug}">
        <div class="cat-badge badge-{row['cat']}">{CAT_ICONS[row['cat']]} {row['cat']}</div>
        <div class="metric-label">{row['label']}</div>
        <div class="metric-value">{price_display}</div>
        <div class="metric-change {cls}">{arrow} {sign}{change:.2f}% aujourd'hui</div>
    </div>""", unsafe_allow_html=True)


def render_position_card(row: pd.Series):
    change    = row["change_pct"]
    sign      = "+" if change > 0 else ""
    cls       = "pos" if change > 0 else ("neg" if change < 0 else "neu")
    slug      = row["cat"].lower()
    delta_eur = row["value_eur"] * change / 100
    qty_label = f"{row['qty']:g} g" if row["ticker"] == "GC=F" else f"{row['qty']:g} unités"
    st.markdown(f"""
    <div class="metric-card {slug}">
        <div class="metric-cat">{row['label']}</div>
        <div class="metric-value">{row['value_eur']:,.0f} €</div>
        <div class="metric-label" style="margin-top:5px;font-size:0.72rem;color:#3a4055">
            {qty_label} × {row['price_eur']:,.2f} €</div>
        <div class="metric-change {cls}">{sign}{change:.2f}% · {sign}{delta_eur:,.0f} € aujourd'hui</div>
    </div>""", unsafe_allow_html=True)


def render_allocation_donut(df: pd.DataFrame):
    by_cat = df.groupby("cat")["value_eur"].sum().reset_index()
    colors = [CAT_COLORS[c] for c in by_cat["cat"]]
    total  = df["value_eur"].sum()
    fig = go.Figure(go.Pie(
        labels=by_cat["cat"], values=by_cat["value_eur"], hole=0.65,
        marker=dict(colors=colors, line=dict(color="#0a0c10", width=3)),
        textinfo="label+percent", textfont=dict(family="DM Sans", size=11, color="#e8eaf0"),
        hovertemplate="<b>%{label}</b><br>%{value:,.0f} €<br>%{percent}<extra></extra>",
    ))
    fig.add_annotation(text=f"<b>{total:,.0f}</b><br><span style='font-size:10px'>EUR</span>",
        x=0.5, y=0.5, showarrow=False,
        font=dict(family="Space Mono", size=14, color="#e8eaf0"), align="center")
    fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(t=15,b=15,l=15,r=15), showlegend=False, height=240)
    return fig


def render_history_chart(df_hist: pd.DataFrame, label: str, color: str):
    if df_hist.empty: return None
    r, g, b = int(color[1:3],16), int(color[3:5],16), int(color[5:7],16)
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=df_hist.index, y=df_hist["Close"], mode="lines", name=label,
        line=dict(color=color, width=1.8), fill="tozeroy",
        fillcolor=f"rgba({r},{g},{b},0.07)",
        hovertemplate="%{x|%d %b %Y}<br><b>%{y:,.2f}</b><extra></extra>"))
    fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(t=8,b=8,l=8,r=8), height=190,
        xaxis=dict(showgrid=False, zeroline=False, tickfont=dict(color="#4a5066", size=9)),
        yaxis=dict(showgrid=True, gridcolor="#1e2330", zeroline=False, tickfont=dict(color="#4a5066", size=9)),
        hovermode="x unified", hoverlabel=dict(bgcolor="#11141a", bordercolor="#2a3045", font=dict(color="#e8eaf0")))
    return fig


def render_rebalancing_bars(rb: dict):
    by_cat = rb["by_cat"]
    cats   = by_cat["cat"].tolist()
    colors = [CAT_COLORS.get(c,"#666") for c in cats]
    fig = go.Figure()
    fig.add_trace(go.Bar(name="Allocation réelle", x=cats, y=by_cat["alloc_real"].tolist(),
        marker=dict(color=colors, line=dict(color="#0a0c10", width=2)),
        text=[f"{v:.1f}%" for v in by_cat["alloc_real"]], textposition="outside",
        textfont=dict(family="Space Mono", size=11, color="#e8eaf0"),
        hovertemplate="<b>%{x}</b><br>Réel : <b>%{y:.1f}%</b><extra></extra>",
        width=0.34, offset=-0.18))
    fig.add_trace(go.Bar(name="Cible", x=cats, y=by_cat["alloc_target"].tolist(),
        marker=dict(color="rgba(255,255,255,0.06)", line=dict(color="rgba(255,255,255,0.18)", width=1.5)),
        text=[f"{v:.0f}%" for v in by_cat["alloc_target"]], textposition="outside",
        textfont=dict(family="Space Mono", size=11, color="#4a5066"),
        hovertemplate="<b>%{x}</b><br>Cible : <b>%{y:.1f}%</b><extra></extra>",
        width=0.34, offset=0.18))
    for i, row in by_cat.iterrows():
        t = row["alloc_target"]
        fig.add_shape(type="rect", x0=i-0.48, x1=i+0.48, y0=max(0,t-DRIFT_THRESHOLD), y1=t+DRIFT_THRESHOLD,
            fillcolor="rgba(255,255,255,0.025)",
            line=dict(color="rgba(255,255,255,0.07)", width=1, dash="dot"), layer="below")
    fig.update_layout(barmode="overlay", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(t=28,b=12,l=8,r=8), height=300,
        legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="right", x=1,
            font=dict(color="#8892a4", size=10), bgcolor="rgba(0,0,0,0)"),
        xaxis=dict(showgrid=False, zeroline=False, tickfont=dict(color="#8892a4", size=12, family="DM Sans")),
        yaxis=dict(showgrid=True, gridcolor="#1e2330", zeroline=False,
            tickfont=dict(color="#4a5066", size=9), ticksuffix="%", range=[0,72]),
        bargap=0.3, hovermode="x")
    return fig


def render_rebalancing_section(rb: dict):
    by_cat = rb["by_cat"]; orders = rb["orders"]; total = rb["total"]; needs_rebal = rb["needs_rebal"]
    st.markdown('<p class="section-title">⚖️ Moteur de Rééquilibrage</p>', unsafe_allow_html=True)
    if needs_rebal:
        st.markdown(f"""<div class="rebal-card danger">
            <span>🔴</span>
            <span style="font-family:'Space Mono',monospace;font-size:0.72rem;letter-spacing:2px;color:#ef476f;margin-left:8px">RÉÉQUILIBRAGE NÉCESSAIRE</span>
            <p style="color:#8892a4;font-size:0.8rem;margin-top:6px;margin-bottom:0">Seuil de {DRIFT_THRESHOLD:.0f}% dépassé.</p>
        </div>""", unsafe_allow_html=True)
    else:
        st.markdown(f"""<div class="rebal-card ok">
            <span>🟢</span>
            <span style="font-family:'Space Mono',monospace;font-size:0.72rem;letter-spacing:2px;color:#06d6a0;margin-left:8px">PORTEFEUILLE ÉQUILIBRÉ</span>
            <p style="color:#8892a4;font-size:0.8rem;margin-top:6px;margin-bottom:0">Tous les actifs sont dans la zone ± {DRIFT_THRESHOLD:.0f}%.</p>
        </div>""", unsafe_allow_html=True)
    st.markdown('<p class="section-title" style="margin-top:18px">État par catégorie</p>', unsafe_allow_html=True)
    for _, row in by_cat.iterrows():
        cat, real, target = row["cat"], row["alloc_real"], row["alloc_target"]
        drift, val, delta, over = row["drift"], row["value_eur"], row["delta_eur"], row["needs_action"]
        sign_d, sign_v = ("+"if drift>=0 else ""), ("+"if delta>=0 else "")
        if over:            status_cls, status_txt, card_cls = "status-err",  f"⚠ Dérive {sign_d}{drift:.1f}% -- Action requise", "danger"
        elif abs(drift)>DRIFT_THRESHOLD*0.6: status_cls, status_txt, card_cls = "status-warn", f"◎ {sign_d}{drift:.1f}% -- Surveiller",         "warn"
        else:               status_cls, status_txt, card_cls = "status-ok",   f"✓ OK ({sign_d}{drift:.1f}%)",                    "ok"
        st.markdown(f"""
        <div class="rebal-card {card_cls}">
          <div style="display:flex;gap:24px;align-items:flex-start">
            <div style="min-width:85px">
              <div class="cat-badge badge-{cat}">{CAT_ICONS[cat]} {cat}</div>
              <div style="font-family:'Space Mono',monospace;font-size:1.2rem;color:#e8eaf0;font-weight:700;margin-top:4px">{real:.1f}%</div>
              <div style="font-size:0.7rem;color:#8892a4">{val:,.0f} €</div>
            </div>
            <div style="color:#2a3045;font-size:1.4rem;margin-top:14px">→</div>
            <div style="min-width:75px">
              <div style="font-size:0.58rem;color:#4a5066;letter-spacing:2px;text-transform:uppercase">Cible</div>
              <div style="font-family:'Space Mono',monospace;font-size:1.2rem;color:#4a5066;font-weight:700;margin-top:4px">{target:.0f}%</div>
              <div style="font-size:0.7rem;color:#3a4055">{row['value_target']:,.0f} €</div>
            </div>
            <div style="flex:1">
              <div style="font-size:0.58rem;color:#4a5066;letter-spacing:2px;text-transform:uppercase">Écart</div>
              <div style="font-family:'Space Mono',monospace;font-size:1.2rem;color:{'#ef476f'if delta>0 else'#06d6a0'};font-weight:700;margin-top:4px">
                {sign_v}{delta:,.0f} €</div>
              <div class="{status_cls}">{status_txt}</div>
            </div>
          </div>
          <div class="drift-bar-bg"><div class="drift-bar-fill" style="width:{min(real,100)}%;background:{CAT_COLORS.get(cat,'#666')}"></div></div>
          <div style="display:flex;justify-content:space-between;font-size:0.6rem;color:#2a3045;margin-top:3px">
            <span>0%</span><span>Cible {target:.0f}% ± {DRIFT_THRESHOLD:.0f}%</span><span>100%</span></div>
        </div>""", unsafe_allow_html=True)
    if orders:
        st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
        st.markdown('<p class="section-title">📋 Ordres à passer</p>', unsafe_allow_html=True)
        sell_parts = [f"{o['amount_eur']:,.0f} € de {o['cat']}" for o in orders if o["action"]=="VENDRE"]
        buy_parts  = [f"{o['amount_eur']:,.0f} € de {o['cat']}" for o in orders if o["action"]=="ACHETER"]
        if sell_parts and buy_parts:
            st.markdown(f"""
            <div style="background:#0d1018;border:1px solid #1e2330;border-radius:10px;
                        padding:14px 18px;margin-bottom:14px;font-size:0.83rem;line-height:1.9;color:#8892a4">
                <b style="color:#e8eaf0">Synthèse :</b>
                Vendre <b style="color:#ef476f">{' + '.join(sell_parts)}</b>
                et réinvestir en <b style="color:#06d6a0">{' + '.join(buy_parts)}</b>.
            </div>""", unsafe_allow_html=True)
        for o in orders:
            is_sell = o["action"]=="VENDRE"
            cls_col = "#ef476f" if is_sell else "#06d6a0"
            sign_v  = "+" if o["drift"]>=0 else ""
            st.markdown(f"""
            <div class="order-card {'order-sell' if is_sell else 'order-buy'}">
                <div style="display:flex;justify-content:space-between;align-items:center">
                    <div>
                        <div class="order-action" style="color:{cls_col}">{'↓ VENDRE' if is_sell else '↑ ACHETER'}</div>
                        <div class="order-amount" style="margin-top:3px">{o['amount_eur']:,.0f} €</div>
                        <div style="font-size:0.7rem;color:#4a5066;margin-top:2px">
                            {CAT_ICONS[o['cat']]} {o['cat']} -- dérive {sign_v}{o['drift']:.1f}%</div>
                    </div>
                    <div style="font-family:'Space Mono',monospace;font-size:2rem;color:{cls_col};opacity:0.2">
                        {'−' if is_sell else '+'}</div>
                </div>
            </div>""", unsafe_allow_html=True)
        st.caption(f"ℹ️ Montants calculés sur {total:,.0f} € de patrimoine total.")


# ═════════════════════════════════════════════════════════════
#  COMPOSANTS UI -- WHALE WATCHDOG (ÉTAPE 3)
# ═════════════════════════════════════════════════════════════

def render_sentiment_gauge(score: float):
    if score >= 65:   label, color, interp = "ACCUMULATION 🟢", "#06d6a0", "Les baleines accumulent. Signal globalement haussier."
    elif score >= 45: label, color, interp = "NEUTRE ⚪",        "#8892a4", "Flux équilibrés. Pas de signal directionnel fort."
    else:             label, color, interp = "PRESSION VENTE 🔴","#ef476f", "Les baleines déposent sur les exchanges. Vigilance."
    fig = go.Figure(go.Indicator(
        mode="gauge+number", value=score,
        number={"suffix":"","font":{"family":"Space Mono","size":28,"color":"#e8eaf0"}},
        gauge={"axis":{"range":[0,100],"tickfont":{"color":"#4a5066","size":9}},
               "bar":{"color":color,"thickness":0.3},"bgcolor":"#11141a","borderwidth":0,
               "steps":[{"range":[0,40],"color":"rgba(239,71,111,0.12)"},
                        {"range":[40,60],"color":"rgba(136,146,164,0.08)"},
                        {"range":[60,100],"color":"rgba(6,214,160,0.12)"}],
               "threshold":{"line":{"color":color,"width":3},"thickness":0.8,"value":score}},
        title={"text":f"<b style='color:{color}'>{label}</b>",
               "font":{"family":"Space Mono","size":10,"color":color}}))
    fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(t=30,b=10,l=20,r=20), height=220, font={"color":"#e8eaf0"})
    return fig, interp


def render_whale_timeline(timeline: pd.DataFrame):
    if timeline.empty: return None
    fig = go.Figure()
    fig.add_trace(go.Bar(x=timeline["hour"], y=timeline["volume_usd"],
        marker_color="#F72585", marker_opacity=0.7,
        hovertemplate="%{x|%H:%M}<br><b>%{customdata}</b><extra></extra>",
        customdata=[_fmt_usd(v) for v in timeline["volume_usd"]]))
    fig.update_layout(paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(t=10,b=10,l=10,r=10), height=160,
        xaxis=dict(showgrid=False, zeroline=False, tickfont=dict(color="#4a5066",size=9), tickformat="%H:%M"),
        yaxis=dict(showgrid=True, gridcolor="#1e2330", zeroline=False, tickfont=dict(color="#4a5066",size=9), tickformat=".2s"),
        bargap=0.15)
    return fig


def render_whale_feed(transactions: list[dict]):
    enriched = sorted([classify_whale(tx) for tx in transactions],
                      key=lambda x: x.get("timestamp",0), reverse=True)
    for tx in enriched:
        sym=tx.get("symbol","?").upper(); usd=tx.get("amount_usd",0); amount=tx.get("amount",0)
        ts=tx.get("timestamp",0); ttype=tx.get("transaction_type","unknown")
        from_own=tx.get("from",{}).get("owner","?"); to_own=tx.get("to",{}).get("owner","?")
        level=tx.get("level","NOTABLE").lower(); sig_col=tx.get("signal_color","#4a5066")
        signal=tx.get("signal","◎ NEUTRE"); lev_col=tx.get("level_color","#4a5066")
        type_icon=WHALE_TYPE_ICONS.get(ttype,"❓"); type_lbl=WHALE_TYPE_LABELS.get(ttype,ttype)
        qty_str = f"{amount:,.0f} {sym}" if amount>=1000 else f"{amount:,.4f} {sym}"
        st.markdown(f"""
        <div class="whale-card {level}">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px">
            <div style="flex:1">
              <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px">
                <span style="font-size:1rem">{type_icon}</span>
                <span style="font-size:0.62rem;letter-spacing:2px;color:#4a5066;text-transform:uppercase">{type_lbl}</span>
                <span style="font-size:0.62rem;padding:1px 7px;border-radius:10px;
                    background:rgba(255,255,255,0.05);color:{lev_col};border:1px solid {lev_col}33;
                    font-family:'Space Mono',monospace">{tx['level']}</span>
              </div>
              <div class="whale-amount">{_fmt_usd(usd)}</div>
              <div class="whale-ts" style="margin-top:2px">{qty_str}</div>
              <div style="margin-top:8px;font-size:0.75rem;color:#4a5066;line-height:1.7">
                <span style="color:#3a4055">De :</span> {from_own}
                <span style="color:#2a3045;margin:0 6px">→</span>
                <span style="color:#3a4055">Vers :</span> {to_own}
              </div>
            </div>
            <div style="text-align:right;min-width:120px">
              <div style="font-size:0.78rem;font-weight:600;color:{sig_col}">{signal}</div>
              <div class="whale-ts" style="margin-top:6px">{_time_ago(ts)}</div>
            </div>
          </div>
        </div>""", unsafe_allow_html=True)


# ═════════════════════════════════════════════════════════════
#  ONGLET 1 -- DASHBOARD GLOBAL
# ═════════════════════════════════════════════════════════════

def show_dashboard():
    col_title, col_refresh = st.columns([4,1])
    with col_title:
        st.markdown("""<div class="wp-header">
            <span class="wp-logo">WealthPilot</span>
            <span class="wp-version">v4.0 · ÉTAPES 1-2</span>
        </div>""", unsafe_allow_html=True)
    with col_refresh:
        if st.button("🔄 Actualiser", use_container_width=True):
            st.cache_data.clear(); st.rerun()

    with st.spinner("Synchronisation des marchés..."):
        eurusd = get_exchange_rate_eurusd()
        df     = compute_portfolio(eurusd)
        rb     = calculate_rebalancing(df)

    total         = df["value_eur"].sum()
    total_chg_eur = (df["value_eur"] * df["change_pct"] / 100).sum()
    total_chg_pct = total_chg_eur / (total - total_chg_eur) * 100 if total else 0

    st.markdown('<p class="total-label">Valeur nette totale estimée</p>', unsafe_allow_html=True)
    c1, _ = st.columns([2,3])
    with c1:
        s = "+" if total_chg_eur >= 0 else ""
        c = "pos" if total_chg_eur >= 0 else "neg"
        st.markdown(f"""
        <div class="total-patrimoine">{total:,.0f} €</div>
        <p class="metric-change {c}" style="font-size:0.88rem">
            {s}{total_chg_eur:,.0f} € · {s}{total_chg_pct:.2f}% aujourd'hui</p>""",
        unsafe_allow_html=True)
    st.markdown(f"""
    <p class="wp-timestamp">Mise à jour : {datetime.now().strftime('%d/%m/%Y %H:%M:%S')} · EUR/USD {eurusd:.4f}</p>
    <hr class="wp-divider">""", unsafe_allow_html=True)

    st.markdown('<p class="section-title">Prix en temps réel</p>', unsafe_allow_html=True)
    for col, (_, row) in zip(st.columns(len(df)), df.iterrows()):
        with col: render_price_card(row)

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
    col_left, col_right = st.columns([3,2])

    with col_left:
        st.markdown('<p class="section-title">Mes positions</p>', unsafe_allow_html=True)
        for col, (_, row) in zip(st.columns(len(df)), df.iterrows()):
            with col: render_position_card(row)
        st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
        st.markdown('<p class="section-title">Récapitulatif</p>', unsafe_allow_html=True)
        df_disp = df[["label","cat","qty","price_eur","value_eur","change_pct"]].copy()
        df_disp.columns = ["Actif","Cat.","Qté","Prix (€)","Valeur (€)","Var. %"]
        df_disp["Prix (€)"]   = df_disp["Prix (€)"].apply(lambda x: f"{x:,.2f}")
        df_disp["Valeur (€)"] = df_disp["Valeur (€)"].apply(lambda x: f"{x:,.0f}")
        df_disp["Var. %"]     = df_disp["Var. %"].apply(lambda x: f"{'+'if x>=0 else''}{x:.2f}%")
        df_disp["Qté"]        = df_disp.apply(lambda r: f"{r['Qté']:g} g" if r["Actif"]=="Or physique" else f"{r['Qté']:g}", axis=1)
        st.dataframe(df_disp.set_index("Actif"), use_container_width=True)
        st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
        st.markdown('<p class="section-title">Évolution des prix</p>', unsafe_allow_html=True)
        period = st.select_slider("Période", options=["1mo","3mo","6mo","1y","2y"], value="6mo", label_visibility="collapsed")
        hist_cols = st.columns(len(MY_ASSETS))
        for i, (ticker, meta) in enumerate(MY_ASSETS.items()):
            with hist_cols[i]:
                st.markdown(f"<p style='font-size:0.7rem;color:#4a5066;margin-bottom:2px'>{meta['label']}</p>", unsafe_allow_html=True)
                fig = render_history_chart(get_history(ticker, period), meta["label"], CAT_COLORS[meta["cat"]])
                if fig: st.plotly_chart(fig, use_container_width=True)
                else:   st.markdown('<div class="placeholder-box">Données indisponibles</div>', unsafe_allow_html=True)

    with col_right:
        st.markdown('<p class="section-title">Répartition actuelle</p>', unsafe_allow_html=True)
        st.plotly_chart(render_allocation_donut(df), use_container_width=True)
        by_cat_sum = df.groupby("cat")["value_eur"].sum()
        for cat, val in by_cat_sum.items():
            st.markdown(f"""
            <div style="display:flex;justify-content:space-between;margin:4px 0;font-size:0.78rem">
                <span style="color:{CAT_COLORS[cat]}">{CAT_ICONS[cat]} {cat}</span>
                <span style="font-family:'Space Mono',monospace;color:#8892a4">{val:,.0f} € · {val/total*100:.1f}%</span>
            </div>""", unsafe_allow_html=True)
        st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
        st.markdown('<p class="section-title">Réel vs Cible</p>', unsafe_allow_html=True)
        st.plotly_chart(render_rebalancing_bars(rb), use_container_width=True)
        st.markdown(f"<div style='font-size:0.67rem;color:#3a4055;text-align:center;margin-top:-10px;margin-bottom:14px'>Zone pointillée = tolérance ± {DRIFT_THRESHOLD:.0f}%</div>", unsafe_allow_html=True)
        render_rebalancing_section(rb)


# ═════════════════════════════════════════════════════════════
#  ONGLET 2 -- WHALE WATCHDOG
# ═════════════════════════════════════════════════════════════

def tab_watchdog():
    api_key = _get_whale_api_key()
    col_h, col_r = st.columns([4,1])
    with col_h:
        st.markdown("""<div class="wp-header">
            <span class="wp-logo" style="color:#F72585">🐋 Whale Watchdog</span>
            <span class="wp-version">v4.0 · ÉTAPE 3</span>
        </div>""", unsafe_allow_html=True)
    with col_r:
        if st.button("🔄 Rafraîchir", use_container_width=True):
            st.cache_data.clear(); st.rerun()

    if api_key is None:
        st.markdown("""<span style="display:inline-block;background:rgba(255,209,102,.1);color:#FFD166;
            border:1px solid rgba(255,209,102,.3);border-radius:20px;font-size:0.62rem;
            letter-spacing:2px;padding:3px 10px;text-transform:uppercase;font-weight:700">
            ⚠ Mode Démo</span>
            <span style="font-size:0.75rem;color:#3a4055;margin-left:10px">
            Ajoutez votre clé dans <code>.streamlit/secrets.toml</code> pour le flux réel.</span>""",
            unsafe_allow_html=True)
    else:
        st.markdown("""<span style="display:inline-block;background:rgba(6,214,160,.1);color:#06d6a0;
            border:1px solid rgba(6,214,160,.3);border-radius:20px;font-size:0.62rem;
            letter-spacing:2px;padding:3px 10px;text-transform:uppercase;font-weight:700">
            🔴 LIVE -- API Connectée</span>""", unsafe_allow_html=True)

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
    col_f1, col_f2, col_f3 = st.columns([2,1,1])
    with col_f1:
        symbols_filter = st.multiselect("Cryptos", options=["BTC","ETH","USDT","USDC"],
            default=["BTC","ETH"], label_visibility="collapsed")
    with col_f2:
        min_usd_m = st.slider("Seuil ($M)", min_value=1, max_value=100, value=1,
            label_visibility="collapsed", help="Seuil minimum en millions de dollars")
    with col_f3:
        lookback = st.select_slider("Fenêtre", options=[1,3,6,12,24], value=24,
            label_visibility="collapsed", format_func=lambda x: f"Dernières {x}h")

    with st.spinner("Surveillance des baleines..."):
        result = fetch_whale_transactions(api_key, min_usd_m * 1_000_000, lookback)

    if result["error"]:
        st.error(f"❌ Erreur API : {result['error']}"); return

    txs_raw  = result["transactions"]
    sym_lower = [s.lower() for s in symbols_filter]
    txs       = [t for t in txs_raw if t.get("symbol","").lower() in sym_lower] if symbols_filter else txs_raw

    if not txs:
        st.markdown('<div class="placeholder-box">Aucune transaction détectée.</div>', unsafe_allow_html=True); return

    stats = compute_whale_stats(txs)

    k1, k2, k3, k4 = st.columns(4)
    with k1: st.markdown(f'<div class="kpi-mini"><div class="kpi-mini-val">{stats["count"]}</div><div class="kpi-mini-lbl">Transactions</div></div>', unsafe_allow_html=True)
    with k2: st.markdown(f'<div class="kpi-mini"><div class="kpi-mini-val">{_fmt_usd(stats["total_volume_usd"])}</div><div class="kpi-mini-lbl">Volume total</div></div>', unsafe_allow_html=True)
    with k3: st.markdown(f'<div class="kpi-mini" style="border-left:3px solid #06d6a0"><div class="kpi-mini-val" style="color:#06d6a0">{_fmt_usd(stats["withdrawal_vol"])}</div><div class="kpi-mini-lbl">Retraits (accum.)</div></div>', unsafe_allow_html=True)
    with k4: st.markdown(f'<div class="kpi-mini" style="border-left:3px solid #ef476f"><div class="kpi-mini-val" style="color:#ef476f">{_fmt_usd(stats["deposit_vol"])}</div><div class="kpi-mini-lbl">Dépôts (vente)</div></div>', unsafe_allow_html=True)

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
    col_left, col_right = st.columns([3,2])

    with col_left:
        st.markdown('<p class="section-title">Volume horaire</p>', unsafe_allow_html=True)
        fig_tl = render_whale_timeline(stats["timeline"])
        if fig_tl: st.plotly_chart(fig_tl, use_container_width=True)

        st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
        st.markdown(f'<p class="section-title">Flux de transactions ({len(txs)} détectées)</p>', unsafe_allow_html=True)
        type_options  = list(set(t.get("transaction_type","unknown") for t in txs))
        type_filter   = st.multiselect("Type", [WHALE_TYPE_LABELS.get(t,t) for t in type_options],
            default=[WHALE_TYPE_LABELS.get(t,t) for t in type_options], label_visibility="collapsed")
        reverse_labels    = {v:k for k,v in WHALE_TYPE_LABELS.items()}
        type_filter_keys  = [reverse_labels.get(t,t) for t in type_filter]
        txs_filtered      = [t for t in txs if t.get("transaction_type") in type_filter_keys]
        render_whale_feed(txs_filtered)

    with col_right:
        st.markdown('<p class="section-title">Indice de Sentiment Baleine</p>', unsafe_allow_html=True)
        fig_gauge, interp = render_sentiment_gauge(stats["sentiment_score"])
        st.plotly_chart(fig_gauge, use_container_width=True)
        st.markdown(f"""<div style="background:#0d1018;border:1px solid #1e2330;border-radius:8px;
            padding:12px 16px;font-size:0.78rem;color:#8892a4;line-height:1.7">
            <b style="color:#e8eaf0">Interprétation :</b> {interp}</div>""", unsafe_allow_html=True)

        st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
        st.markdown('<p class="section-title">Volume par crypto</p>', unsafe_allow_html=True)
        total_vol = stats["total_volume_usd"]
        for sym, vol in stats["by_symbol"].items():
            pct   = vol / total_vol * 100 if total_vol else 0
            color = "#F72585" if sym in ["btc","eth"] else "#4a5066"
            st.markdown(f"""
            <div style="display:flex;justify-content:space-between;align-items:center;padding:7px 0;border-bottom:1px solid #1e2330">
                <span style="font-family:'Space Mono',monospace;font-size:0.75rem;color:{color};text-transform:uppercase">{sym}</span>
                <div style="flex:1;margin:0 10px;background:#1e2330;border-radius:4px;height:4px">
                    <div style="width:{pct}%;background:{color};height:4px;border-radius:4px"></div></div>
                <span style="font-family:'Space Mono',monospace;font-size:0.7rem;color:#8892a4">{_fmt_usd(vol)}</span>
            </div>""", unsafe_allow_html=True)


# ═════════════════════════════════════════════════════════════
#  ONGLET 3 -- NOTIFICATIONS  (ÉTAPE 4 -- NOUVEAU)
# ═════════════════════════════════════════════════════════════

def tab_notifications():
    """
    Centre de contrôle des notifications WealthPilot.
    Permet de tester, configurer et déclencher manuellement les alertes.
    Architecture : chaque type d'alerte est indépendant et combinable.
    """
    col_h, _ = st.columns([4, 1])
    with col_h:
        st.markdown("""<div class="wp-header">
            <span class="wp-logo" style="color:#FFD166">🔔 Notifications</span>
            <span class="wp-version">v4.0 · ÉTAPE 4</span>
        </div>""", unsafe_allow_html=True)

    # ── Statut des canaux ─────────────────────────────────────
    st.markdown('<p class="section-title">Statut des canaux</p>', unsafe_allow_html=True)

    has_telegram = _get_telegram_config() is not None
    has_email    = _get_email_config()    is not None

    c1, c2 = st.columns(2)
    with c1:
        tg_status = ("🟢 Configuré", "#06d6a0") if has_telegram else ("🔴 Non configuré", "#ef476f")
        st.markdown(f"""
        <div class="notif-card telegram">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <div>
              <span class="channel-badge ch-telegram">📱 Telegram</span>
              <div style="font-size:0.82rem;color:#8892a4;margin-top:8px">
                Notifications push instantanées sur votre téléphone.
                Idéal pour les alertes urgentes (baleines critiques).
              </div>
            </div>
            <div style="font-family:'Space Mono',monospace;font-size:0.75rem;color:{tg_status[1]};
                        white-space:nowrap;margin-left:12px">{tg_status[0]}</div>
          </div>
          <div style="margin-top:12px;font-size:0.7rem;color:#3a4055">
            Cooldown : Drift {NOTIF_COOLDOWN_MIN['drift']}min · Baleine Crit. {NOTIF_COOLDOWN_MIN['whale_crit']}min
          </div>
        </div>""", unsafe_allow_html=True)
    with c2:
        em_status = ("🟢 Configuré", "#06d6a0") if has_email else ("🔴 Non configuré", "#ef476f")
        st.markdown(f"""
        <div class="notif-card email">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <div>
              <span class="channel-badge ch-email">📧 Email</span>
              <div style="font-size:0.82rem;color:#8892a4;margin-top:8px">
                Rapport HTML complet avec tableau d'allocation et ordres détaillés.
                Idéal pour les alertes de rééquilibrage.
              </div>
            </div>
            <div style="font-family:'Space Mono',monospace;font-size:0.75rem;color:{em_status[1]};
                        white-space:nowrap;margin-left:12px">{em_status[0]}</div>
          </div>
          <div style="margin-top:12px;font-size:0.7rem;color:#3a4055">
            Compatible Gmail, Outlook, OVH · Format HTML riche
          </div>
        </div>""", unsafe_allow_html=True)

    if not has_telegram and not has_email:
        st.warning("⚠️ Aucun canal configuré. Ajoutez vos identifiants dans `.streamlit/secrets.toml` (voir onglet ⚙️ Paramètres).")

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)

    # ── Sélection des canaux d'envoi ──────────────────────────
    st.markdown('<p class="section-title">Canaux d\'envoi</p>', unsafe_allow_html=True)
    col_ch1, col_ch2, col_ch3 = st.columns(3)
    with col_ch1:
        use_telegram = st.checkbox("📱 Telegram", value=has_telegram, disabled=not has_telegram)
    with col_ch2:
        use_email    = st.checkbox("📧 Email",    value=has_email,    disabled=not has_email)
    with col_ch3:
        ignore_cooldown = st.checkbox("⏩ Ignorer le cooldown (test)", value=False,
            help="Force l'envoi même si la notification a déjà été envoyée récemment")

    channels = []
    if use_telegram: channels.append("telegram")
    if use_email:    channels.append("email")

    # Bypass cooldown temporaire pour les tests — stocké en session, pas en global
    st.session_state["_bypass_cooldown"] = ignore_cooldown

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)

    # ── Chargement des données actuelles ─────────────────────
    with st.spinner("Chargement du portefeuille..."):
        eurusd    = get_exchange_rate_eurusd()
        df        = compute_portfolio(eurusd)
        rb        = calculate_rebalancing(df)
        api_key   = _get_whale_api_key()
        whale_res = fetch_whale_transactions(api_key, WHALE_MIN_USD, WHALE_LOOKBACK_H)
        whale_txs = whale_res.get("transactions", [])
        enriched  = [classify_whale(tx) for tx in whale_txs]
        critiques = [tx for tx in enriched if tx.get("level") in ["CRITIQUE", "MAJEUR"]]

    # ══════════════════════════════════════════════════════════
    # DÉCLENCHEURS D'ALERTES
    # ══════════════════════════════════════════════════════════
    st.markdown('<p class="section-title">Déclencheurs d\'alertes</p>', unsafe_allow_html=True)

    # ── 1. Alerte Rééquilibrage ───────────────────────────────
    rebal_active = rb["needs_rebal"]
    rebal_cls    = "active" if rebal_active else "inactive"
    st.markdown(f"""
    <div class="trigger-card {rebal_cls}">
      <div style="display:flex;justify-content:space-between;align-items:flex-start">
        <div>
          <div style="font-size:0.65rem;letter-spacing:3px;color:#4a5066;text-transform:uppercase;margin-bottom:6px">
            DÉCLENCHEUR 1</div>
          <div style="font-size:0.9rem;color:#e8eaf0;font-weight:600">⚖️ Rééquilibrage</div>
          <div style="font-size:0.78rem;color:#8892a4;margin-top:4px">
            {'<b style="color:#ef476f">Actif</b> -- ' + str(len(rb["orders"])) + ' ordre(s) requis'
             if rebal_active else
             '<span style="color:#3a4055">Inactif -- portefeuille équilibré</span>'}
          </div>
        </div>
        <div style="font-family:'Space Mono',monospace;font-size:0.7rem;color:#4a5066">
          Cooldown {NOTIF_COOLDOWN_MIN['drift']} min</div>
      </div>
    </div>""", unsafe_allow_html=True)

    _, col_r2 = st.columns([3, 1])
    with col_r2:
        if st.button("🚀 Envoyer", key="send_drift", use_container_width=True,
                     disabled=(not channels or not rb["orders"])):
            with st.spinner("Envoi..."):
                results = fire_drift_alert(rb, channels)
            _render_notif_results(results)

    # ── 2. Alerte Baleine ─────────────────────────────────────
    whale_active = len(critiques) > 0
    whale_cls    = "active" if whale_active else "inactive"
    st.markdown(f"""
    <div class="trigger-card {whale_cls}">
      <div style="display:flex;justify-content:space-between;align-items:flex-start">
        <div>
          <div style="font-size:0.65rem;letter-spacing:3px;color:#4a5066;text-transform:uppercase;margin-bottom:6px">
            DÉCLENCHEUR 2</div>
          <div style="font-size:0.9rem;color:#e8eaf0;font-weight:600">🐋 Baleines critiques / majeures</div>
          <div style="font-size:0.78rem;color:#8892a4;margin-top:4px">
            {'<b style="color:#FFD166">' + str(len(critiques)) + ' baleine(s) détectée(s)</b>'
             if whale_active else
             '<span style="color:#3a4055">Inactif -- aucune baleine critique récente</span>'}
          </div>
        </div>
        <div style="font-family:'Space Mono',monospace;font-size:0.7rem;color:#4a5066">
          Cooldown 15-30 min</div>
      </div>
    </div>""", unsafe_allow_html=True)

    _, col_w2 = st.columns([3, 1])
    with col_w2:
        if st.button("🚀 Envoyer", key="send_whale", use_container_width=True,
                     disabled=(not channels or not critiques)):
            with st.spinner("Envoi..."):
                all_results = []
                for tx in critiques[:3]:   # Max 3 baleines par envoi
                    r = fire_whale_alert(tx, channels)
                    all_results.extend(r)
            _render_notif_results(all_results)

    # ── 3. Alerte de Prix ─────────────────────────────────────
    st.markdown(f"""
    <div class="trigger-card active" style="margin-top:10px">
      <div style="display:flex;justify-content:space-between;align-items:flex-start">
        <div>
          <div style="font-size:0.65rem;letter-spacing:3px;color:#4a5066;text-transform:uppercase;margin-bottom:6px">
            DÉCLENCHEUR 3</div>
          <div style="font-size:0.9rem;color:#e8eaf0;font-weight:600">📊 Alerte de variation de prix</div>
          <div style="font-size:0.78rem;color:#8892a4;margin-top:4px">
            Déclenche si un actif dépasse le seuil de variation journalière configuré.
          </div>
        </div>
        <div style="font-family:'Space Mono',monospace;font-size:0.7rem;color:#4a5066">
          Cooldown {NOTIF_COOLDOWN_MIN['price_alert']} min</div>
      </div>
    </div>""", unsafe_allow_html=True)

    col_p1, _, col_p3 = st.columns([2, 1, 1])
    with col_p1:
        price_threshold = st.slider(
            "Seuil de variation (%)", min_value=2, max_value=20, value=5, step=1,
            label_visibility="collapsed",
            help="Alerte si un actif varie de plus de X% sur la journée",
        )
        # Affiche les actifs qui dépassent déjà le seuil
        triggered = df[df["change_pct"].abs() >= price_threshold]
        if not triggered.empty:
            st.markdown(
                f"<p style='font-size:0.75rem;color:#FFD166'>⚠ {len(triggered)} actif(s) dépassent ± {price_threshold}% aujourd'hui</p>",
                unsafe_allow_html=True)
        else:
            st.markdown(
                f"<p style='font-size:0.75rem;color:#3a4055'>Aucun actif ne dépasse ± {price_threshold}% aujourd'hui</p>",
                unsafe_allow_html=True)
    with col_p3:
        if st.button("🚀 Envoyer", key="send_price", use_container_width=True,
                     disabled=(not channels)):
            with st.spinner("Vérification des prix..."):
                all_results = []
                for _, row in df.iterrows():
                    r = fire_price_alert(row, price_threshold, channels)
                    all_results.extend(r)
                if not all_results:
                    all_results = [{"channel": "info", "ok": True,
                                    "error": f"Aucun actif ne dépasse ± {price_threshold}% -- pas d'alerte envoyée"}]
            _render_notif_results(all_results)

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)

    # ── 4. Test de connexion ──────────────────────────────────
    st.markdown('<p class="section-title">Test de connexion</p>', unsafe_allow_html=True)
    col_t1, col_t2, col_t3 = st.columns([2, 1, 1])
    with col_t1:
        st.markdown("""
        <div style="font-size:0.8rem;color:#8892a4;padding:8px 0">
            Envoyez un message de test pour vérifier que vos canaux fonctionnent correctement.
        </div>""", unsafe_allow_html=True)
    with col_t3:
        if st.button("📤 Test", key="send_test", use_container_width=True,
                     disabled=not channels):
            test_msg = (
                f"✅ <b>WealthPilot -- Test de connexion</b>\n\n"
                f"🕐 {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n"
                f"📊 Portefeuille : <code>{df['value_eur'].sum():,.0f} €</code>\n"
                f"📡 Canaux actifs : {', '.join(channels)}\n\n"
                f"<i>Votre système d'alertes WealthPilot est opérationnel.</i>"
            )
            test_html = _email_html_body(
                "Test de connexion",
                f"""<p>Votre système d'alertes <strong>WealthPilot</strong> fonctionne correctement.</p>
                <hr>
                <table style="font-size:0.85rem">
                  <tr><td style="color:#4a5066;padding:6px 0">Date</td>
                      <td style="font-family:monospace">{datetime.now().strftime('%d/%m/%Y %H:%M:%S')}</td></tr>
                  <tr><td style="color:#4a5066;padding:6px 0">Portefeuille</td>
                      <td style="font-family:monospace">{df['value_eur'].sum():,.0f} €</td></tr>
                  <tr><td style="color:#4a5066;padding:6px 0">Canaux</td>
                      <td style="font-family:monospace">{', '.join(channels)}</td></tr>
                </table>""",
                color="#06d6a0",
            )
            results = []
            if "telegram" in channels:
                r = send_telegram(test_msg)
                results.append({"channel": "Telegram", **r})
            if "email" in channels:
                r = send_email("✅ WealthPilot -- Test de connexion", test_html)
                results.append({"channel": "Email", **r})
            _render_notif_results(results)

    # ── Journal des dernières notifications ───────────────────
    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
    st.markdown('<p class="section-title">Journal des notifications (24h)</p>', unsafe_allow_html=True)
    log = _load_notif_log()
    if log:
        log_df = pd.DataFrame([
            {"Événement": k.split(":",1)[1] if ":" in k else k,
             "Type": k.split(":",1)[0] if ":" in k else "?",
             "Envoyé à": datetime.fromisoformat(v).strftime("%d/%m %H:%M")}
            for k, v in sorted(log.items(), key=lambda x: x[1], reverse=True)
        ])
        st.dataframe(log_df, use_container_width=True, hide_index=True)
    else:
        st.markdown('<div class="placeholder-box" style="padding:24px">Aucune notification envoyée dans les dernières 24h.</div>',
                    unsafe_allow_html=True)


# ═════════════════════════════════════════════════════════════
#  ONGLET 4 -- PARAMÈTRES
# ═════════════════════════════════════════════════════════════

def tab_parametres():
    st.markdown('<p class="section-title">Configuration du portefeuille</p>', unsafe_allow_html=True)
    st.info("""
    **Quantités :** `MY_ASSETS` ~ligne 32 → clé `"qty"`.  
    **Allocations cibles :** `TARGET_ALLOCATION` ~ligne 63 (total = 100).  
    **Tolérance drift :** `DRIFT_THRESHOLD` ~ligne 68.  
    **Seuil Whale Alert :** `WHALE_MIN_USD` ~ligne 73.  
    **Cooldowns notifications :** `NOTIF_COOLDOWN_MIN` ~ligne 107.
    """)

    ca, cb = st.columns(2)
    with ca:
        st.markdown('<p class="section-title" style="margin-top:16px">Actifs</p>', unsafe_allow_html=True)
        for ticker, meta in MY_ASSETS.items():
            unit = "g" if meta.get("unit") == "grams" else "u."
            st.markdown(f"""
            <div style="display:flex;justify-content:space-between;padding:9px 0;
                        border-bottom:1px solid #1e2330;font-size:0.8rem">
                <span style="color:{CAT_COLORS[meta['cat']]}">{CAT_ICONS[meta['cat']]} {meta['label']}</span>
                <span style="font-family:'Space Mono',monospace;color:#8892a4">{meta['qty']:g} {unit}</span>
            </div>""", unsafe_allow_html=True)
    with cb:
        st.markdown('<p class="section-title" style="margin-top:16px">Cibles & Seuils</p>', unsafe_allow_html=True)
        for cat, pct in TARGET_ALLOCATION.items():
            st.markdown(f"""
            <div style="display:flex;justify-content:space-between;padding:9px 0;
                        border-bottom:1px solid #1e2330;font-size:0.8rem">
                <span style="color:{CAT_COLORS[cat]}">{CAT_ICONS[cat]} {cat}</span>
                <span style="font-family:'Space Mono',monospace;color:#e8eaf0">{pct:.0f}%</span>
            </div>""", unsafe_allow_html=True)
        st.markdown(f"""
        <div style="display:flex;justify-content:space-between;padding:9px 0;
                    border-bottom:1px solid #1e2330;font-size:0.78rem;color:#4a5066">
            <span>Tolérance drift</span>
            <span style="font-family:'Space Mono',monospace">± {DRIFT_THRESHOLD:.0f}%</span>
        </div>
        <div style="display:flex;justify-content:space-between;padding:9px 0;font-size:0.78rem;color:#4a5066">
            <span>Seuil Whale Alert</span>
            <span style="font-family:'Space Mono',monospace">{_fmt_usd(WHALE_MIN_USD)}</span>
        </div>""", unsafe_allow_html=True)

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
    st.markdown('<p class="section-title">Secrets -- .streamlit/secrets.toml</p>', unsafe_allow_html=True)
    st.code("""
# ── Whale Alert API ───────────────────────────────────────
[api_keys]
whale_alert = "votre_clé_whale_alert"

# ── Telegram Bot ──────────────────────────────────────────
# 1. Parlez à @BotFather sur Telegram → /newbot
# 2. Copiez le token ici
# 3. Démarrez une conversation avec votre bot
# 4. Récupérez votre chat_id sur https://api.telegram.org/bot<TOKEN>/getUpdates
[telegram]
bot_token = "123456789:ABCdefGHI..."
chat_id   = "987654321"

# ── Email SMTP (Gmail) ────────────────────────────────────
# 1. Activez la vérification en 2 étapes sur votre compte Google
# 2. Allez dans Sécurité → Mots de passe des applications
# 3. Créez un mot de passe pour "WealthPilot"
[email]
smtp_host = "smtp.gmail.com"
smtp_port = 587
sender    = "monbot@gmail.com"
password  = "xxxx xxxx xxxx xxxx"   # Mot de passe d'application (16 car.)
recipient = "moi@email.com"
""", language="toml")

    st.markdown('<hr class="wp-divider">', unsafe_allow_html=True)
    if st.button("🔄 Vider le cache"):
        st.cache_data.clear()
        st.success("Cache vidé !")


# ═════════════════════════════════════════════════════════════
#  POINT D'ENTRÉE
# ═════════════════════════════════════════════════════════════

def main():
    inject_css()
    tab1, tab2, tab3, tab4 = st.tabs([
        "📈  Dashboard Global",
        "🐋  Whale Watchdog",
        "🔔  Notifications",
        "⚙️  Paramètres",
    ])
    with tab1: show_dashboard()
    with tab2: tab_watchdog()
    with tab3: tab_notifications()
    with tab4: tab_parametres()


if __name__ == "__main__":
    main()
