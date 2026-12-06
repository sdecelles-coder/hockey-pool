# app.py
"""Dashboard NHL : stats (API NHL) + contrats (PuckPedia) + pool ESPN.
Lance : python -m streamlit run app.py

Sources :
- nhl_stats.json     : stats (update_stats.py / tâche planifiée)
- nhl_contracts.json : contrats (script local refresh_contracts.py — lecture seule ici)
- espn_owned.json    : rosters du pool ESPN (bouton 'Update pool')

Jointures :
- stats <-> contrats : playerId == nhl_id
- stats <-> pool ESPN: par nom normalisé

Coloration : Nordic bleu 60%, autres managers gris 80%, libres transparents.
Filtres combinables au-dessus de chaque tableau.
"""

import concurrent.futures
import difflib
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone

import pandas as pd
import streamlit as st

import espn_roster as er
import draft_engine as de
import matchup_log as ml
import update_stats as us
import player_status as ps
import seasons as seasons_mod
import app_settings

STATS_FILE = "nhl_stats.json"
CONTRACTS_FILE = "nhl_contracts.json"

# PuckPedia (Cloudflare) renvoie 403 aux IP des serveurs Streamlit Community
# Cloud (et aux runners GitHub Actions) : le fetch en direct des contrats y est
# donc impossible. Les contrats se mettent à jour EN DEHORS de l'app, via le
# script local `refresh_contracts.py` (fetch depuis une IP résidentielle/corpo,
# puis commit/push de nhl_contracts.json pour que Cloud le récupère). L'app ne
# fait que LIRE nhl_contracts.json et afficher l'âge du cache.
# Détection : Streamlit Community Cloud exécute l'app sous l'utilisateur
# « appuser » (HOME=/home/appuser).
IS_CLOUD = os.environ.get("HOME", "") == "/home/appuser"

# Contrats mis à jour manuellement et occasionnellement (script local) : on
# n'alerte sur la fraîcheur qu'au-delà de 7 jours.
CONTRACTS_STALE_H = 24 * 7

# Anti-tableaux-vides en début de saison : tant que la saison LIVE cumule moins
# de ce total de matchs joués (tous joueurs confondus), on affiche les stats de
# la dernière saison archivée. ~200 = quelques soirées de matchs NHL ; au-delà,
# bascule automatique vers la saison en cours.
LIVE_SEASON_MIN_GP = 200

COLOR_MINE = "rgba(0, 114, 206, 0.60)"     # bleu Nordique
COLOR_OTHER = "rgba(128, 128, 128, 0.80)"  # gris
COLOR_TARGET = "rgba(255, 224, 102, 0.45)" # jaune pâle (cibles au repêchage)
COLOR_NONE = ""

POOL_ABBR = {
    "Quebec Nordic": "QUE",
    "Montreal Canadiens": "MTL",
    "Pittsburgh Penguins": "PIT",
    "Buffalo Sabres": "BUF",
    "Chicago Blackhawks": "CHI",
    "Tampa Bay Lightning": "TBL",
    "Los Angeles Kings": "LAK",
    "Anaheim Ducks": "ANA",
    "Colorado Avalanche": "COL",
    "Ottawa Senators": "OTT",
}


def pool_abbr(name):
    if not name:
        return "—"
    return POOL_ABBR.get(name, name[:3].upper())


st.set_page_config(page_title="NHL Stats + Contrats + Pool", layout="wide")

# Compacter : réduire la marge du haut de page (sans casser l'alignement)
st.markdown("""
<style>
.block-container { padding-top: 2rem; }
</style>
""", unsafe_allow_html=True)


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def fmt_age(iso):
    if not iso:
        return "jamais"
    try:
        dt = datetime.fromisoformat(iso)
        delta = datetime.now(timezone.utc) - dt
        h = int(delta.total_seconds() // 3600)
        if h < 1:
            return "il y a < 1 h"
        if h < 24:
            return f"il y a {h} h"
        return f"il y a {h // 24} j"
    except ValueError:
        return iso


def _updated_today(path):
    """True si le JSON `path` a un updated_at tombant aujourd'hui (heure locale).

    Sert à sauter le refresh Stats/Contrats quand les données du matin sont déjà
    en place. Fichier absent, sans updated_at ou illisible -> False (on rafraîchit,
    comportement sûr).
    """
    data = load_json(path, {}) or {}
    iso = data.get("updated_at")
    if not iso:
        return False
    try:
        dt = datetime.fromisoformat(iso).astimezone()  # UTC -> tz locale
    except ValueError:
        return False
    return dt.date() == datetime.now().astimezone().date()


def norm_name(name):
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = s.lower()
    s = re.sub(r"[.'-]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ----------------------------------------------------------------------
# Chargement
# ----------------------------------------------------------------------
REFRESH_TIMEOUT = 30

# ---------- Auto-refresh au chargement (réveil Streamlit Community Cloud) -----
if "_auto_refreshed" not in st.session_state:
    _status_box = st.status("⏳ Actualisation automatique des données…", expanded=True)
    with _status_box:
        _ph_stats = st.empty()
        _ph_pool = st.empty()
        _ph_contracts = st.empty()
        # Les stats sont dispo chaque matin : on ne les re-télécharge pas si leur
        # JSON est déjà daté d'aujourd'hui (heure locale). Le Pool ESPN, lui, est
        # toujours rafraîchi à chaque ouverture. Le bouton 📊 force toujours la MàJ
        # (il n'utilise pas ce test). Les contrats ne sont JAMAIS rafraîchis par
        # l'app : mise à jour uniquement via le script local refresh_contracts.py.
        _stats_fresh = _updated_today(STATS_FILE)

        if _stats_fresh:
            _ph_stats.write("✅ **Stats NHL** : déjà à jour (aujourd'hui)")
        else:
            _ph_stats.write("📊 **Stats NHL** : récupération en cours…")
        _ph_pool.write("🏒 **Pool ESPN** : récupération en cours…")
        _ph_contracts.write("🔒 **Contrats** : mise à jour via `refresh_contracts.py` (local)")

        def _task_stats():
            us.main()

        def _task_pool():
            # Rafraîchit les saisons ESPN pertinentes (Repêchage + Saison) dérivées
            # du manifeste. Échec seulement si AUCUNE n'a pu être récupérée (la
            # nouvelle saison peut ne pas encore exister sur ESPN en intersaison).
            _errs = []
            _got = 0
            for _yr in seasons_mod.espn_seasons_to_refresh():
                try:
                    er.update_owned(_yr)
                    _got += 1
                except Exception as _e:
                    _errs.append(f"{_yr}: {_e}")
            if not _got:
                raise RuntimeError("; ".join(_errs) or "aucune saison ESPN")

        _rf_res = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as _ex:
            _futures = {
                _ex.submit(_task_pool): ("pool", _ph_pool, "🏒 Pool ESPN"),
            }
            if not _stats_fresh:
                _futures[_ex.submit(_task_stats)] = (
                    "stats", _ph_stats, "📊 Stats NHL")
            _done, _not_done = concurrent.futures.wait(
                list(_futures.keys()), timeout=REFRESH_TIMEOUT
            )
            for _f in _done:
                _key, _ph, _lbl = _futures[_f]
                try:
                    _f.result()
                    _rf_res[_key] = "ok"
                    _ph.write(f"✅ **{_lbl}** : à jour")
                except Exception as _e:
                    _rf_res[_key] = "error"
                    _ph.write(f"❌ **{_lbl}** : erreur — {_e}")
            for _f in _not_done:
                _key, _ph, _lbl = _futures[_f]
                _rf_res[_key] = "timeout"
                _ph.write(
                    f"⚠️ **{_lbl}** : délai {REFRESH_TIMEOUT} s dépassé "
                    "— données précédentes conservées"
                )
                _f.cancel()

        if all(v == "ok" for v in _rf_res.values()):
            _status_box.update(
                label="✅ Données actualisées", state="complete", expanded=False
            )
        else:
            _status_box.update(
                label="⚠️ Actualisation partielle — voir détails",
                state="error",
                expanded=True,
            )

    time.sleep(1.2)
    st.session_state["_auto_refreshed"] = True
    st.session_state["_refresh_results"] = _rf_res
    st.rerun()

# ----------------------------------------------------------------------
# Sélecteur de saison : choisit d'où charger stats + contrats.
#   - saison en cours / tampon -> fichiers racine (live, MàJ quotidienne)
#   - saison archivée          -> archive/<saison>/{stats,contracts}.json (figés)
# Par défaut : la plus récente (1re option). Voir seasons.py / season_admin.py.
# ----------------------------------------------------------------------
_season_opts = seasons_mod.list_selectable()
with st.sidebar:
    _sel_label = st.selectbox(
        "Saison", [o["label"] for o in _season_opts], index=0, key="season_select"
    )
    # Contrôle global du mode d'affichage (Dispo + coloration), appliqué à
    # TOUS les onglets. Repêchage : dispo/couleurs pilotées par le plan manuel
    # (onglet Pool STM) — gris = Autre DG, bleu = mes joueurs, jaune = cibles,
    # « Pool Team » ESPN conservé à titre informatif. Saison : possession ESPN.
    #
    # Persistance : le choix est sauvegardé sur GitHub (via cloud_store, comme
    # le plan de repêchage et les statuts manuels), donc il reste permanent
    # d'une session à l'autre et survit aux redémarrages du Cloud, tant qu'on ne
    # le change pas manuellement. On restaure la valeur persistée au 1er passage,
    # puis on la réécrit à chaque modification via le callback on_change.
    _MODE_OPTS = ["🏒 Repêchage", "📅 Saison"]
    if "team_mode" not in st.session_state:
        _saved_mode = app_settings.get("team_mode")
        st.session_state["team_mode"] = (
            _saved_mode if _saved_mode in _MODE_OPTS else _MODE_OPTS[0]
        )

    def _persist_team_mode():
        app_settings.set("team_mode", st.session_state["team_mode"])

    st.radio(
        "Mode d'affichage", _MODE_OPTS, horizontal=True,
        key="team_mode", on_change=_persist_team_mode,
        help="Repêchage : dispo/couleurs selon ton plan (Repêchage et Settings). "
             "Saison : possession réelle collectée par ESPN.",
    )
_sel = next(o for o in _season_opts if o["label"] == _sel_label)
STATS_PATH = str(_sel["stats_path"])
CONTRACTS_PATH = str(_sel["contracts_path"])
_SEL_IS_LIVE = _sel["kind"] in ("active", "buffer")

stats = load_json(STATS_PATH, None)

# Génération automatique des stats si le fichier est absent.
if stats is None:
    if _SEL_IS_LIVE:
        # Cas live (ex. après un clone où nhl_stats.json n'aurait pas été versionné).
        st.warning(f"`{STATS_PATH}` introuvable — génération automatique des stats "
                   "NHL en cours (10–20 secondes)…")
        try:
            import update_stats
            with st.spinner("Récupération des stats depuis l'API NHL…"):
                update_stats.main()
            st.success("Stats générées. Rechargement…")
            st.rerun()
        except Exception as e:
            st.error(
                f"Échec de la génération automatique : {e}\n\n"
                f"Lance manuellement `python update_stats.py` dans un terminal, "
                "puis recharge la page."
            )
            st.stop()
    else:
        # Saison archivée manquante : rien à régénérer (archive figée).
        st.error(
            f"Archive de la saison **{_sel_label}** introuvable (`{STATS_PATH}`).\n\n"
            "Choisis une autre saison dans le menu de gauche."
        )
        st.stop()

# Anti-tableaux-vides : en début de saison la nouvelle saison est quasi vide. On
# affiche alors les stats de la dernière saison archivée (contrats restent live),
# jusqu'à ce que la saison en cours ait assez de données -> bascule auto.
_stats_from_last_season = None
if _SEL_IS_LIVE and stats is not None:
    _live_gp = sum((p.get("gp") or 0) for p in stats.get("players", []))
    if _live_gp < LIVE_SEASON_MIN_GP:
        _arch_sid = seasons_mod.latest_archived()
        if _arch_sid:
            _arch_stats_path, _ = seasons_mod.archive_paths(_arch_sid)
            _arch_stats = load_json(str(_arch_stats_path), None)
            if _arch_stats and _arch_stats.get("players"):
                stats = _arch_stats
                _stats_from_last_season = _arch_sid

contracts_db = load_json(CONTRACTS_PATH, {"contracts": {}})
cache = contracts_db.get("contracts", {})

# Rosters ESPN selon le mode d'affichage (radio « team_mode » de la barre
# latérale) : Repêchage -> ancienne saison ESPN, Saison -> nouvelle. La saison
# est dérivée du manifeste (seasons.py) — aucune saisie d'année manuelle.
_draft_mode_now = str(st.session_state.get("team_mode", "🏒 Repêchage")).startswith("🏒")
_espn_season = seasons_mod.espn_season_for_mode(_draft_mode_now)   # saison demandée
_espn_effective = _espn_season                                     # saison réellement affichée
_espn_fallback = False
espn_db = er.load_owned(_espn_season)
owned = espn_db.get("owned", {})
# Si la nouvelle saison n'a pas encore de roster (fichier absent en intersaison),
# on retombe sur l'ancienne pour ne pas vider les tableaux de possession.
if not owned and not _draft_mode_now:
    _fallback_season = seasons_mod.espn_season_for_mode(True)
    if _fallback_season != _espn_season:
        _fb_db = er.load_owned(_fallback_season)
        if _fb_db.get("owned"):
            espn_db = _fb_db
            owned = _fb_db.get("owned", {})
            _espn_effective = _fallback_season
            _espn_fallback = True

# Indicateur visible de la saison ESPN active selon le mode (permet de vérifier
# que le mode Repêchage/Saison change bien la saison interrogée).
_pool_msg = f"🏒 Pool ESPN : saison **{_espn_season}**"
if _espn_fallback:
    _pool_msg += (f" — pas encore de roster, affichage de **{_espn_effective}** "
                  "en attendant (bascule auto au repêchage ESPN)")
st.sidebar.caption(_pool_msg)

if _stats_from_last_season:
    st.sidebar.caption(
        f"📊 Stats affichées : **{seasons_mod.fmt_season(_stats_from_last_season)}** "
        "— la saison en cours n'a pas encore assez de données (bascule auto)."
    )

players = stats.get("players", [])
# Saison en cours entamée (stats de la saison courante avec des matchs joués) :
# une recrue manuelle toujours sans vrai nhl_id devient alors suspecte.
SEASON_STARTED = (not _stats_from_last_season
                  and any((p.get("gp") or 0) > 0 for p in players))


# ----------------------------------------------------------------------
# Statut roster : overrides MANUELS uniquement (voir player_status.py).
#   - "rookie"  : recrue/nouveau absent des stats -> injecté comme jouable.
#   - "retired" : retraité -> ligne rouge, retiré des tableaux actifs.
# Le manuel gagne toujours ; il n'y a plus d'auto-détection NHL ni de suspects.
# ----------------------------------------------------------------------
_stats_ids = {str(p.get("playerId")) for p in players}
_STATUS = ps.load_status()              # {id: {status, name, position, team, age, note}}

# Un override manuel peut avoir un id synthétique (« manual:… ») alors que le
# joueur possède en réalité un vrai nhl_id (stats NHL ou contrat PuckPedia ;
# ex. recrue saisie en libre : Gavin McKenna, Ivar Stenberg…). Garder les deux
# ids créait des DOUBLONS (une ligne recrue + la ligne stats). On relie donc
# l'id manuel à son vrai nhl_id via le nom normalisé et on MIGRE tout vers ce
# dernier : statut manuel, plan de repêchage et alignement. Migration
# persistée une seule fois (ensuite il n'y a plus d'alias à résoudre).
_REAL_ID_BY_NAME = {}
for _p in players:                       # les stats priment sur les contrats
    _nm = norm_name(_p.get("name") or "")
    if _nm:
        _REAL_ID_BY_NAME.setdefault(_nm, str(_p.get("playerId")))
for _cid, _c in cache.items():
    _nm = norm_name(_c.get("name") or "")
    if _nm:
        _REAL_ID_BY_NAME.setdefault(_nm, _cid)

MANUAL_ALIAS = {}                        # {id manuel: vrai nhl_id}
for _pid, _e in _STATUS.items():
    if _pid in cache or _pid in _stats_ids:   # déjà un vrai nhl_id
        continue
    if _e.get("distinct"):               # homonyme confirmé : jamais fusionné
        continue
    _rid = _REAL_ID_BY_NAME.get(norm_name(_e.get("name") or ""))
    if _rid and _rid != _pid:
        MANUAL_ALIAS[_pid] = _rid


def _migrate_aliases(data, aliases):
    """Re-keye {id: valeur} vers les vrais ids. Une entrée déjà présente sous
    le vrai id gagne. Retourne (nouveau dict, modifié ?)."""
    if not any(a in data for a in aliases):
        return data, False
    out = {}
    for k, v in data.items():
        rid = aliases.get(k)
        if rid is None:
            out[k] = v
        elif rid not in data:
            out[rid] = v
    return out, True


if MANUAL_ALIAS:
    _STATUS, _chg = _migrate_aliases(_STATUS, MANUAL_ALIAS)
    if _chg:
        ps.save_status(_STATUS)
    _plan, _chg = _migrate_aliases(de.load_plan(), MANUAL_ALIAS)
    if _chg:
        de.save_plan(_plan)
    _lineup, _chg = _migrate_aliases(de.load_lineup(), MANUAL_ALIAS)
    if _chg:
        de.save_lineup(_lineup)

RETIRED_IDS = {pid for pid, e in _STATUS.items() if e.get("status") == "retired"}
ROOKIE_IDS = {pid for pid, e in _STATUS.items() if e.get("status") == "rookie"}
# Une recrue qui a joué au moins un match NHL cette saison n'est plus
# « NOUVEAU » : elle redevient un joueur actif (le statut manuel ne sert plus
# qu'à l'injecter tant qu'elle est absente des stats).
_PLAYED_IDS = {str(p.get("playerId")) for p in players if (p.get("gp") or 0) > 0}
NEW_IDS = ROOKIE_IDS - _PLAYED_IDS


def _contract_by_id(player_id):
    """Contrat d'un joueur, en résolvant un éventuel id manuel vers son nhl_id."""
    pid = str(player_id)
    return cache.get(MANUAL_ALIAS.get(pid, pid), {})


# Recrues absentes des stats : on fabrique une ligne « joueur » jouable (les
# recrues déjà présentes dans les stats gardent leurs stats, juste marquées).
for _pid in ROOKIE_IDS:
    if _pid in _stats_ids:
        continue
    players.append(ps.make_rookie_row(_pid, _STATUS[_pid], _contract_by_id(_pid)))

# Contractants sans stats : PuckPedia a un contrat pour eux mais ils n'ont aucune
# stat NHL cette saison (signés hors NHL, blessés, prospects sous contrat, ou
# stats pas encore publiées en intersaison). On les injecte comme lignes jouables
# (stats vides) pour que TOUS les joueurs sous contrat apparaissent dans les
# tableaux Patineurs/Gardiens. On saute ceux déjà représentés (stats, recrues via
# id manuel, retraités) pour éviter les doublons.
_covered_ids = set(_stats_ids) | ROOKIE_IDS | RETIRED_IDS
for _cid, _c in cache.items():
    if _cid in _covered_ids:
        continue
    players.append(ps.make_rookie_row(_cid, {}, _c))

# Lookup des lignes joueur (augmentées) par id — sert à réinjecter les recrues
# dans les tables scorées qui filtrent par GP.
PLAYERS_BY_ID = {str(p.get("playerId")): p for p in players}


def statut_for(player_id):
    pid = str(player_id)
    if pid in RETIRED_IDS:
        return "RET"
    if pid in NEW_IDS:
        return "NOUVEAU"
    return "actif"


def is_new(player_id):
    return str(player_id) in NEW_IDS


def is_retired(player_id):
    return str(player_id) in RETIRED_IDS


# Toasts de confirmation après l'auto-refresh
if "_refresh_results" in st.session_state:
    _res_toast = st.session_state.pop("_refresh_results")
    _toast_labels = {"stats": "📊 Stats NHL", "pool": "🏒 Pool ESPN"}
    for _k, _v in _res_toast.items():
        _n = _toast_labels.get(_k, _k)
        if _v == "ok":
            st.toast(f"{_n} : données à jour", icon="✅")
        elif _v == "timeout":
            st.toast(f"{_n} : délai {REFRESH_TIMEOUT} s dépassé — données conservées", icon="⚠️")
        else:
            st.toast(f"{_n} : erreur lors de la mise à jour", icon="❌")


# ----------------------------------------------------------------------
# Jointures
# ----------------------------------------------------------------------
def contract_for(player_id):
    if player_id is None:
        return {}
    return _contract_by_id(player_id)


def pool_for(player_name):
    entry = owned.get(norm_name(player_name))
    if not entry:
        return None, False
    return entry.get("pool_team"), entry.get("is_mine", False)


def expiry_label(c):
    etype = c.get("expiry_status")
    eyear = c.get("expiry_year")
    if etype and eyear:
        return f"{etype} {eyear}"
    return etype or "—"


def players_with_cap(player_type):
    """Liste des joueurs d'un type, enrichis du cap_hit depuis les contrats."""
    out = []
    for p in players:
        if p.get("type") != player_type:
            continue
        c = contract_for(p.get("playerId"))
        q = dict(p)
        q["cap_hit_value"] = c.get("cap_hit_value", 0) if c else 0
        q["signing_status"] = c.get("signing_status") if c else None
        out.append(q)
    return out


def build_df(player_type):
    rows = []
    for p in players:
        if p.get("type") != player_type:
            continue
        c = contract_for(p.get("playerId"))
        pool_team, is_mine = pool_for(p.get("name"))
        base = {
            "_pid": str(p.get("playerId")),
            "_mine": is_mine,
            "_owned": pool_team is not None,
            "_new": is_new(p.get("playerId")),
            "_retired": is_retired(p.get("playerId")),
            "_pool_full": pool_team or "",
            "Nom": p["name"],
            "Statut": statut_for(p.get("playerId")),
            "NHL Team": p.get("team"),
            "Pool Team": pool_abbr(pool_team) if pool_team else "—",
            "Pos": p.get("position"),
            "Âge": int(p["age"]) if str(p.get("age") or "").strip().isdigit() else None,
            "GP": p.get("gp"),
            "Cap Hit": c.get("cap_hit_value", 0) if c else 0,
            "Signing": c.get("signing_status") or "—",
            "Expiry": expiry_label(c) if c else "—",
            "Clauses": c.get("clauses") or "—",
        }
        if player_type == "skater":
            base.update({
                "G": p.get("goals"), "A": p.get("assists"),
                "Pts": p.get("points"), "+/-": p.get("plus_minus"),
                "PIM": p.get("pim"), "PPP": p.get("ppp"),
                "SOG": p.get("sog"), "HIT": p.get("hits"),
            })
        else:
            base.update({
                "V": p.get("wins"), "D": p.get("losses"),
                "DPr": p.get("ot_losses"), "Moy": p.get("gaa"),
                "%Arr": p.get("sv_pct"), "BL": p.get("shutouts"),
            })
        rows.append(base)
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------
# Actions d'update
# ----------------------------------------------------------------------
def run_stats_update():
    with st.spinner("Récupération des stats depuis l'API NHL…"):
        try:
            us.main()
        except Exception as e:
            st.error(f"Échec stats : {e}")
            return
    st.rerun()


def run_pool_update():
    with st.spinner("Récupération des rosters ESPN…"):
        total = 0
        errs = []
        for yr in seasons_mod.espn_seasons_to_refresh():
            try:
                total += er.update_owned(yr)["count"]
            except Exception as e:
                errs.append(f"{yr}: {e}")
        if errs and not total:
            st.error("Échec ESPN : " + " ; ".join(errs))
            return
        msg = f"Pool mis à jour : {total} joueurs possédés."
        if errs:
            msg += f" (saison ignorée — {' ; '.join(errs)})"
        st.success(msg)
    st.rerun()


# ----------------------------------------------------------------------
# En-tête compact
# ----------------------------------------------------------------------
st.markdown("#### 🏒 NHL — Stats, Contrats & Pool")
hc1, hc2, hc3 = st.columns([4, 1.3, 1.3])

# Vérification ancienneté des contrats
_contracts_age_h = None
if contracts_db.get("updated_at"):
    try:
        _cdt = datetime.fromisoformat(contracts_db["updated_at"])
        _contracts_age_h = (datetime.now(timezone.utc) - _cdt).total_seconds() / 3600
    except Exception:
        pass

hc1.caption(
    f"**{len(players)}** joueurs · **{len(cache)}** contrats · "
    f"**{len(owned)}** pool — "
    f"Stats {fmt_age(stats.get('updated_at'))} · "
    f"Contrats {fmt_age(contracts_db.get('updated_at'))}"
    + (" ⚠️" if _contracts_age_h is not None and _contracts_age_h > CONTRACTS_STALE_H else "")
    + f" · Pool {fmt_age(espn_db.get('updated_at'))}"
)

if _contracts_age_h is not None and _contracts_age_h > CONTRACTS_STALE_H:
    st.warning(
        f"⚠️ Les contrats datent de plus de **{int(_contracts_age_h // 24)} j** — "
        "mise à jour manuelle : lance `python refresh_contracts.py` en local.",
        icon="🔔",
    )
if hc2.button("📊 Stats", width="stretch", help="Mettre à jour les stats NHL"):
    run_stats_update()
if hc3.button("🏒 Pool", width="stretch", help="Update pool (ESPN)"):
    run_pool_update()


# ----------------------------------------------------------------------
# Cap Hit total par équipe de pool
# ----------------------------------------------------------------------
def pool_cap_summary():
    totals = {}
    for p in players:
        pool_team, _ = pool_for(p.get("name"))
        if not pool_team:
            continue
        c = contract_for(p.get("playerId"))
        cap = c.get("cap_hit_value", 0) if c else 0
        totals[pool_team] = totals.get(pool_team, 0) + cap
    if not totals:
        return pd.DataFrame()
    return pd.DataFrame(
        [{"Équipe de pool": k, "Cap Hit total": v} for k, v in totals.items()]
    ).sort_values("Cap Hit total", ascending=False)


# ----------------------------------------------------------------------
# Coloration
# ----------------------------------------------------------------------
COLOR_RETIRED = "rgba(200, 0, 0, 0.35)"    # ligne rouge : retraité (manuel)
COLOR_NEW_TEXT = "#159e46"                  # texte vert : recrue/nouveau (manuel)


def row_style(row):
    if row.get("_retired"):
        return [f"background-color: {COLOR_RETIRED}" for _ in row]
    if row.get("_new"):
        return [f"color: {COLOR_NEW_TEXT}; font-weight: 600" for _ in row]
    if row.get("_mine"):
        color = COLOR_MINE
    elif row.get("_target"):
        color = COLOR_TARGET
    elif row.get("_owned"):
        color = COLOR_OTHER
    else:
        color = COLOR_NONE
    return [f"background-color: {color}" if color else "" for _ in row]


# ----------------------------------------------------------------------
# Barre de filtres + application
# ----------------------------------------------------------------------
def status_match(row, status):
    if status == "Tous":
        return True
    if status == "Libres":
        return not row["_owned"]
    if status == "Possédés":
        return row["_owned"]
    if status == "Mon équipe":
        return row["_mine"]
    return True


def apply_filters(df, key_prefix, player_type):
    """Affiche la barre de filtres (repliable) et retourne le DataFrame filtré."""
    with st.expander("🔧 Filtres", expanded=False):
        # Ligne 1 : recherche + NHL Team + Pool Team
        r1 = st.columns([2, 1, 1])
        search = r1[0].text_input("🔎 Nom", key=f"{key_prefix}_search",
                                  placeholder="ex. McDavid")
        nhl_teams = ["Toutes"] + sorted(t for t in df["NHL Team"].dropna().unique())
        nhl_sel = r1[1].selectbox("NHL Team", nhl_teams, key=f"{key_prefix}_nhl")
        pool_opts = ["Toutes"] + sorted(POOL_ABBR.get(p, p)
                                        for p in {v for v in df["_pool_full"] if v})
        pool_sel = r1[2].selectbox("Pool Team", pool_opts, key=f"{key_prefix}_pool")
        # Filtre possession en boutons (renommé « Possession » pour éviter la
        # confusion avec la colonne « Statut » = statut roster du joueur).
        r1b = st.columns([2, 1])
        status = r1b[0].segmented_control(
            "Possession", ["Tous", "Libres", "Possédés", "Mon équipe"],
            default="Tous", key=f"{key_prefix}_status") or "Tous"
        tier_order = ["🌟 Superstar", "🔥 Excellent", "⭐ Très bon", "✓ Bon", "· Moyen"]
        tier_present = set(df["Tier"].dropna().unique())
        tier_all = [t for t in tier_order if t in tier_present]
        tier_sel = r1b[1].multiselect("Tier", tier_all, default=[],
                                      key=f"{key_prefix}_tier")

        # Ligne 2 : Position (multi, patineurs) + Âge + GP min + Cap min-max
        cmax_m = (int(df["Cap Hit"].max()) // 1_000_000) if not df["Cap Hit"].dropna().empty else 0
        cmax_m = max(1, cmax_m)
        ages = df["Âge"].dropna()
        amin, amax = (int(ages.min()), int(ages.max())) if not ages.empty else (18, 45)
        gpmax = int(df["GP"].max()) if not df["GP"].dropna().empty else 0
        gpmax = max(1, gpmax)

        if player_type == "skater":
            r2 = st.columns([2, 2, 1, 2])
            pos_all = sorted(p for p in df["Pos"].dropna().unique())
            pos_sel = r2[0].multiselect("Position", pos_all, default=[],
                                        key=f"{key_prefix}_pos")
            age_rng = r2[1].slider("Âge", amin, amax, (amin, amax),
                                   key=f"{key_prefix}_age")
            gp_min = r2[2].slider("GP min", 0, gpmax, 0, key=f"{key_prefix}_gp")
            cap_rng = r2[3].slider("Cap ($M)", 0, cmax_m, (0, cmax_m),
                                   key=f"{key_prefix}_cap")
        else:
            r2 = st.columns([2, 1, 2])
            pos_sel = []
            age_rng = r2[0].slider("Âge", amin, amax, (amin, amax),
                                   key=f"{key_prefix}_age")
            gp_min = r2[1].slider("GP min", 0, gpmax, 0, key=f"{key_prefix}_gp")
            cap_rng = r2[2].slider("Cap ($M)", 0, cmax_m, (0, cmax_m),
                                   key=f"{key_prefix}_cap")

    # Application des filtres
    view = df.copy()
    if search:
        view = view[view["Nom"].str.contains(search, case=False, na=False)]
    if nhl_sel != "Toutes":
        view = view[view["NHL Team"] == nhl_sel]
    if pool_sel != "Toutes":
        view = view[view["Pool Team"] == pool_sel]
    if status != "Tous":
        view = view[view.apply(lambda r: status_match(r, status), axis=1)]
    if pos_sel:
        view = view[view["Pos"].isin(pos_sel)]
    if tier_sel:
        view = view[view["Tier"].isin(tier_sel)]
    view = view[view["Âge"].fillna(-1).between(age_rng[0], age_rng[1]) | view["Âge"].isna()]
    view = view[view["GP"].fillna(0) >= gp_min]
    view = view[view["Cap Hit"].fillna(0).between(cap_rng[0] * 1_000_000,
                                                  cap_rng[1] * 1_000_000)]
    return view


def apply_sort(view, key_prefix, display_cols, default_col):
    """Barre de tri multi-colonnes : l'ordre de sélection = priorité du tri,
    chaque colonne ayant son propre sens (↓ décroissant / ↑ croissant)."""
    with st.expander("↕️ Tri", expanded=False):
        sort_cols = st.multiselect(
            "Colonnes de tri (l'ordre de sélection définit la priorité)",
            display_cols,
            default=[default_col] if default_col in display_cols else [],
            key=f"{key_prefix}_sortcols",
        )
        ascending = []
        # Un sens de tri par colonne, réparti sur des lignes de 4 pour rester lisible.
        for start in range(0, len(sort_cols), 4):
            chunk = sort_cols[start:start + 4]
            cols = st.columns(len(chunk))
            for i, c in enumerate(chunk):
                key = f"{key_prefix}_dir_{c}"
                st.session_state.setdefault(key, True)  # True = décroissant par défaut
                cols[i].toggle(
                    f"{c} {'↓' if st.session_state[key] else '↑'}",
                    key=key,
                    help="Activé = décroissant (↓), désactivé = croissant (↑)")
                ascending.append(not st.session_state[key])

    active = [(c, a) for c, a in zip(sort_cols, ascending) if c in view.columns]
    if active:
        view = view.sort_values(
            by=[c for c, _ in active],
            ascending=[a for _, a in active],
            na_position="last",
        )
    return view


_CONTRACT_COLS = ("Bonus jeun.", "Signing", "Expiry", "Clauses")


def render_tab(player_type, key_prefix, sort_col, display_cols):
    df = build_df(player_type)

    # Valeur / Valeur/$M / Tier / Bonus jeunesse : z-scores composites pilotés
    # par les réglages sauvegardés du Pool STM (draft_settings.json).
    cfg = de.load_settings()
    min_gp = int(cfg.get("min_gp", 20))
    youth_w = float(cfg.get("youth_w", 0.15))
    ref_age = int(cfg.get("ref_age", 27))
    if player_type == "skater":
        scored = de.compute_scores(players_with_cap("skater"), "skater",
                                   cfg.get("skater"), min_gp,
                                   youth_weight=youth_w, ref_age=ref_age,
                                   weights_d=cfg.get("def"))
    else:
        scored = de.compute_scores(players_with_cap("goalie"), "goalie",
                                   cfg.get("goalie"), min_gp,
                                   youth_weight=youth_w, ref_age=ref_age)
    de.assign_tiers(scored)
    sc_by_id = {str(p["playerId"]): p for p in scored}
    df["Valeur"] = df["_pid"].map(lambda i: sc_by_id.get(i, {}).get("value"))
    df["Valeur/$M"] = df["_pid"].map(lambda i: sc_by_id.get(i, {}).get("value_per_m"))
    df["Tier"] = df["_pid"].map(lambda i: sc_by_id.get(i, {}).get("tier", "—"))
    df["Bonus jeun."] = df["_pid"].map(lambda i: sc_by_id.get(i, {}).get("youth_bonus"))

    # Dispo + possession. En mode repêchage, on tient compte du marquage manuel
    # (plan) de l'onglet Pool STM ; en mode saison, de la possession ESPN.
    plan = de.load_plan()
    draft_mode = str(st.session_state.get("team_mode", "🏒 Repêchage")).startswith("🏒")

    def _dispo_owner(row):
        """Retourne (Dispo, _mine, _owned, _target).

        En mode repêchage la coloration suit la colonne Dispo (pilotée par le
        plan manuel) et non la possession ESPN : bleu = mes joueurs
        (protégés + ajoutés), jaune pâle = cibles, gris = Autre DG, rien =
        Libre. La colonne « Pool Team » (ESPN) reste affichée à titre
        informatif — un joueur non marqué dans le plan reste « Libre ».
        """
        if draft_mode:
            s = plan.get(row["_pid"])
            if s == "mine":
                return "Moi", True, True, False        # bleu
            if s == "added":
                return "➕ Ajouté", True, True, False    # bleu (mon équipe)
            if s == "other":
                return "Autre DG", False, True, False   # gris
            if s == "target":
                return "🎯 Cible", False, False, True    # jaune pâle
            return "Libre", False, False, False
        # Mode saison : possession ESPN (déjà dans _mine / _owned)
        if row["_mine"]:
            return "Moi", True, True, False
        if row["_owned"]:
            return (row["Pool Team"] if row["Pool Team"] != "—" else "Possédé"), False, True, False
        return "Libre", False, False, False

    if df.empty:
        df["Dispo"] = pd.Series(dtype="object")
        df["_target"] = pd.Series(dtype="bool")
    else:
        _info = df.apply(_dispo_owner, axis=1, result_type="expand")
        df["Dispo"] = _info[0]
        df["_mine"] = _info[1]
        df["_owned"] = _info[2]
        df["_target"] = _info[3]

    view = apply_filters(df, key_prefix, player_type)
    view = apply_sort(view, key_prefix, display_cols, sort_col)

    style_cols = display_cols + ["_mine", "_owned", "_target", "_new",
                                 "_retired"]

    def _int(v):
        return f"{int(v)}" if pd.notna(v) else "—"

    def _float2(v):
        return f"{v:.2f}" if pd.notna(v) else "—"

    fmt = {"Cap Hit": lambda v: f"${v:,.0f}" if v else "—"}
    if "Âge" in display_cols:
        fmt["Âge"] = _int
    for col in ("GP", "G", "A", "Pts", "+/-", "PIM", "PPP", "SOG", "HIT",
                "V", "D", "DPr", "BL"):
        if col in display_cols:
            fmt[col] = _int
    for col in ("Valeur", "Valeur/$M", "Bonus jeun."):
        if col in display_cols:
            fmt[col] = _float2
    styled = (view[style_cols].style
              .apply(row_style, axis=1)
              .format(fmt))

    show_contract = st.toggle(
        "Afficher Bonus jeun., Signing, Expiry et Clauses", value=True,
        key=f"{key_prefix}_show_contract")
    shown_cols = [c for c in display_cols
                  if show_contract or c not in _CONTRACT_COLS]

    st.dataframe(
        styled, hide_index=True, width="stretch",
        height=1090,
        column_order=shown_cols,
        column_config={"_mine": None, "_owned": None, "_target": None,
                       "_new": None, "_retired": None},
    )
    n_mine = int(view["_mine"].sum())
    n_owned = int(view["_owned"].sum())
    n_ret = int(view["_retired"].sum())
    n_new = int(view["_new"].sum())
    st.caption(f"{len(view)} joueurs — {n_mine} dans mon équipe, "
               f"{n_owned} possédés · {n_new} recrues, {n_ret} retraités")


# ----------------------------------------------------------------------
# Onglet Meilleurs joueurs disponibles (ESPN) & Prospects
# ----------------------------------------------------------------------
_FA_RATE_CATS = {"GAA", "SV%"}   # déjà des moyennes : jamais divisées par GP


def fa_category_leaders(ptype, min_gp=5, per_game=False, top_n=20,
                        positions=None):
    """Meilleurs joueurs DISPONIBLES dans la ligue ESPN, par catégorie du pool.

    Disponible = présent dans les stats LNH, absent de tous les rosters ESPN du
    pool (agent libre ou au ballottage) et non retraité.

    Retourne (leaders, multi) :
      - leaders : {cat: [ {player, value, rank}, ... ] }  (top_n par catégorie)
      - multi   : liste de joueurs triée par nb de top-N (desc) puis par score
                  (somme de top_n + 1 - rang sur chaque catégorie).
    """
    cats = de.SKATER_CATS if ptype == "skater" else de.GOALIE_CATS
    pool = []
    for p in players:
        if p.get("type") != ptype or (p.get("gp") or 0) < min_gp:
            continue
        if positions and p.get("position") not in positions:
            continue
        if pool_for(p.get("name"))[0] is not None or is_retired(p.get("playerId")):
            continue
        pool.append(p)

    leaders = {}
    hits = {}   # playerId -> {"player", "cats": {cat: rank}, "score"}
    for label, src in cats:
        higher = de.CAT_DIRECTION.get(label, True)
        vals = []
        for p in pool:
            v = p.get(src)
            if v is None:
                continue
            v = float(v)
            if per_game and label not in _FA_RATE_CATS:
                v = v / max(p.get("gp") or 1, 1)
            # Un total nul (ou +/- négatif) n'est pas un « bon » joueur dans la
            # catégorie : on ne le classe pas, même s'il resterait de la place.
            if label not in _FA_RATE_CATS and v <= 0:
                continue
            vals.append((v, p))
        vals.sort(key=lambda t: t[0], reverse=higher)
        top = []
        for rank, (v, p) in enumerate(vals[:top_n], start=1):
            top.append({"player": p, "value": v, "rank": rank})
            h = hits.setdefault(str(p.get("playerId")),
                                {"player": p, "cats": {}, "score": 0})
            h["cats"][label] = rank
            h["score"] += top_n + 1 - rank
        leaders[label] = top

    multi = sorted(hits.values(),
                   key=lambda h: (len(h["cats"]), h["score"]), reverse=True)
    return leaders, multi


def render_fa_leaders():
    """Section « Meilleurs joueurs disponibles » de l'onglet Agents libres."""
    st.markdown("### 🆓 Meilleurs joueurs disponibles (ESPN)")
    st.caption(
        "Joueurs absents de tous les rosters du pool ESPN (agents libres ou au "
        "ballottage), classés dans chaque catégorie du pool. Un joueur présent "
        "dans le top de **plusieurs catégories** remonte en tête de la liste "
        "« Multi-catégories »."
    )
    if not owned:
        st.warning("Rosters ESPN non chargés : impossible de savoir qui est "
                   "disponible. Lance la mise à jour du pool (barre latérale).")
        return

    with st.expander("⚙️ Filtres", expanded=True):
        c1, c2, c3, c4, c5 = st.columns(5)
        ptype_lbl = c1.radio("Type joueur", ["Patineurs", "Gardiens"],
                             horizontal=True, key="fal_ptype")
        ptype = "skater" if ptype_lbl == "Patineurs" else "goalie"
        if ptype == "skater":
            pos = c2.multiselect("Positions", ["C", "L", "R", "D"],
                                 default=["C", "L", "R", "D"], key="fal_pos")
        else:
            pos = None
            c2.caption("Gardiens : toutes positions")
        max_gp = max([p.get("gp") or 0 for p in players
                      if p.get("type") == ptype] or [1])
        min_gp = c3.slider("GP minimum", 1, max(int(max_gp), 2),
                           min(5, int(max_gp)), key=f"fal_min_gp_{ptype}")
        base = c4.radio("Base", ["Totaux", "Par match"], horizontal=True,
                        key="fal_base")
        top_n = c5.slider("Top N par catégorie", 5, 50, 20, step=5,
                          key="fal_top_n")

    per_game = base == "Par match"
    leaders, multi = fa_category_leaders(ptype, min_gp=min_gp,
                                         per_game=per_game, top_n=top_n,
                                         positions=pos)
    cats = [lbl for lbl, _ in (de.SKATER_CATS if ptype == "skater"
                               else de.GOALIE_CATS)]

    # Valeur / Valeur/$M : mêmes z-scores composites que les onglets
    # Patineurs/Gardiens (réglages sauvegardés du Pool STM).
    cfg = de.load_settings()
    scored = de.compute_scores(
        players_with_cap(ptype), ptype,
        cfg.get("skater" if ptype == "skater" else "goalie"),
        int(cfg.get("min_gp", 20)),
        youth_weight=float(cfg.get("youth_w", 0.15)),
        ref_age=int(cfg.get("ref_age", 27)),
        **({"weights_d": cfg.get("def")} if ptype == "skater" else {}))
    sc_by_id = {str(s["playerId"]): s for s in scored}

    def _val(p, key):
        return sc_by_id.get(str(p.get("playerId")), {}).get(key)

    _val_cfg = {
        "Valeur": st.column_config.NumberColumn("Valeur", format="%.2f"),
        "Valeur/$M": st.column_config.NumberColumn("Valeur/$M", format="%.2f"),
    }

    def _fmt_val(cat, v):
        if v is None:
            return "—"
        if cat == "GAA":
            return f"{v:.2f}"
        if cat == "SV%":
            return f"{v:.3f}"
        return f"{v:.2f}" if per_game else f"{int(v)}"

    def _cat_raw(p, cat):
        src = dict(de.SKATER_CATS + de.GOALIE_CATS)[cat]
        return p.get(src)

    # --- Multi-catégories -------------------------------------------------
    st.markdown(f"#### ⭐ Multi-catégories (présents dans ≥ 2 top {top_n})")
    rows = []
    for h in multi:
        if len(h["cats"]) < 2:
            continue
        p = h["player"]
        row = {
            "Nom": p.get("name"),
            "NHL Team": p.get("team", ""),
            "Pos": p.get("position", ""),
            "Âge": p.get("age"),
            "GP": p.get("gp") or 0,
            f"Nb top {top_n}": len(h["cats"]),
            "Score": h["score"],
            "Valeur": _val(p, "value"),
            "Valeur/$M": _val(p, "value_per_m"),
            "Catégories": ", ".join(f"{c} #{r}" for c, r in
                                    sorted(h["cats"].items(),
                                           key=lambda t: t[1])),
        }
        for c in cats:
            row[c] = _fmt_val(c, _cat_raw(p, c))
        rows.append(row)
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     height=min(600, 35 * len(rows) + 40),
                     column_config=_val_cfg)
        st.caption(
            f"{len(rows)} joueurs disponibles dans au moins 2 catégories. "
            f"Score = somme de ({top_n} + 1 − rang) sur chaque catégorie "
            "(départage à nombre de top égal). Valeurs des colonnes de "
            "catégorie : totaux de la saison. Valeur et Valeur/$M : mêmes "
            "calculs que les onglets Patineurs/Gardiens (vide sous le GP "
            "minimum des réglages ou sans contrat)."
        )
    else:
        st.info(f"Aucun joueur disponible n'est dans le top {top_n} de "
                "plusieurs catégories avec ces filtres.")

    # --- Par catégorie ---------------------------------------------------
    st.markdown(f"#### 📊 Top {top_n} disponibles par catégorie"
                + (" (par match)" if per_game else ""))
    n_by_id = {str(h["player"].get("playerId")): len(h["cats"]) for h in multi}
    for tab, cat in zip(st.tabs(cats), cats):
        with tab:
            top = leaders.get(cat) or []
            if not top:
                st.info("Aucun joueur disponible classé dans cette catégorie.")
                continue
            df_cat = pd.DataFrame([{
                "Rang": t["rank"],
                "Nom": t["player"].get("name"),
                "NHL Team": t["player"].get("team", ""),
                "Pos": t["player"].get("position", ""),
                "GP": t["player"].get("gp") or 0,
                cat: _fmt_val(cat, t["value"]),
                f"Nb top {top_n}": n_by_id.get(str(t["player"].get("playerId")), 1),
                "Valeur": _val(t["player"], "value"),
                "Valeur/$M": _val(t["player"], "value_per_m"),
            } for t in top])
            st.dataframe(df_cat, hide_index=True, width="stretch",
                         height=min(740, 35 * len(df_cat) + 40),
                         column_config=_val_cfg)


def render_fa_tab():
    """Meilleurs joueurs disponibles (ESPN) + prospects (non possédés)."""

    sk_sc = de.compute_scores(players_with_cap("skater"), "skater", min_gp=1,
                               youth_weight=0.15, ref_age=27)
    go_sc = de.compute_scores(players_with_cap("goalie"), "goalie", min_gp=1,
                               youth_weight=0.15, ref_age=27)
    all_sc = de.assign_tiers(sk_sc + go_sc)
    score_by_id = {str(p["playerId"]): p for p in all_sc}

    rows_fa = []
    for p in players:
        c = contract_for(p.get("playerId"))
        pool_team, is_mine = pool_for(p.get("name"))
        sc = score_by_id.get(str(p.get("playerId")), {})
        expiry_year = (c.get("expiry_year") or "") if c else ""
        expiry_status = (c.get("expiry_status") or "") if c else ""
        row = {
            "_owned": pool_team is not None,
            "_mine": is_mine,
            "_new": is_new(p.get("playerId")),
            "_retired": is_retired(p.get("playerId")),
            "_expiry_year": expiry_year,
            "_type": p.get("type", ""),
            "Nom": p["name"],
            "Statut": statut_for(p.get("playerId")),
            "NHL Team": p.get("team", ""),
            "Pool Team": pool_abbr(pool_team) if pool_team else "—",
            "Pos": p.get("position", ""),
            "Âge": int(p["age"]) if str(p.get("age") or "").strip().isdigit() else None,
            "GP": p.get("gp") or 0,
            "Cap Hit": (c.get("cap_hit_value") or 0) if c else 0,
            "FA": expiry_status,
            "Expiry": expiry_label(c) if c else "—",
            "Clauses": (c.get("clauses") or "—") if c else "—",
            "Tier": sc.get("tier", "—"),
            "Valeur": sc.get("value"),
            "G": p.get("goals") if p.get("type") == "skater" else None,
            "A": p.get("assists") if p.get("type") == "skater" else None,
            "Pts": p.get("points") if p.get("type") == "skater" else None,
            "+/-": p.get("plus_minus") if p.get("type") == "skater" else None,
            "PPP": p.get("ppp") if p.get("type") == "skater" else None,
            "SOG": p.get("sog") if p.get("type") == "skater" else None,
            "V": p.get("wins") if p.get("type") == "goalie" else None,
            "Moy": p.get("gaa") if p.get("type") == "goalie" else None,
            "%Arr": p.get("sv_pct") if p.get("type") == "goalie" else None,
            "BL": p.get("shutouts") if p.get("type") == "goalie" else None,
        }
        rows_fa.append(row)

    adf = pd.DataFrame(rows_fa)

    def _int_fa(v):
        return f"{int(v)}" if pd.notna(v) else "—"

    _fmt_fa = {
        "Cap Hit": lambda v: f"${v / 1_000_000:.2f}M" if v else "—",
        "Valeur": lambda v: f"{v:.2f}" if pd.notna(v) else "—",
        "Moy": lambda v: f"{v:.2f}" if pd.notna(v) else "—",
        "%Arr": lambda v: f"{v:.3f}" if pd.notna(v) else "—",
        "G": _int_fa, "A": _int_fa, "Pts": _int_fa, "+/-": _int_fa,
        "PIM": _int_fa, "PPP": _int_fa, "SOG": _int_fa, "HIT": _int_fa,
    }

    def _show(df_show, display_cols, height=500):
        if df_show.empty:
            st.info("Aucun joueur avec ces critères.")
            return
        ok_disp = [c for c in display_cols if c in df_show.columns]
        ok_style = ok_disp + [c for c in ("_mine", "_owned", "_new",
                                          "_retired")
                              if c in df_show.columns]
        styled = (df_show[ok_style].style
                  .apply(row_style, axis=1)
                  .format(_fmt_fa, na_rep="—"))
        st.dataframe(styled, hide_index=True, width="stretch", height=height,
                     column_order=ok_disp,
                     column_config={"_mine": None, "_owned": None, "_new": None,
                                    "_retired": None})

    # ------------------------------------------------------------------
    # Section 1 : Meilleurs joueurs disponibles sur ESPN
    # ------------------------------------------------------------------
    render_fa_leaders()

    st.divider()

    # ------------------------------------------------------------------
    # Section 2 : Prospects
    # ------------------------------------------------------------------
    st.markdown("### 🌱 Prospects à surveiller")
    st.caption(
        "Jeunes joueurs non possédés dans le pool, triés par Valeur "
        "(bonus jeunesse : +0.15/an sous 27 ans inclus)."
    )

    with st.expander("⚙️ Filtres", expanded=True):
        p1, p2, p3, p4 = st.columns(4)
        max_age = p1.slider("Âge maximum", 18, 26, 23, key="pro_max_age")
        pro_ptype = p2.selectbox(
            "Type joueur", ["Tous", "Patineurs", "Gardiens"], key="pro_ptype"
        )
        pro_hide = p3.checkbox("Masquer possédés", value=True, key="pro_hide")
        pro_min_gp = p4.slider("GP minimum", 0, 40, 5, key="pro_min_gp")

    pro_df = adf[
        adf["Âge"].notna() & (adf["Âge"] <= max_age) & (adf["GP"] >= pro_min_gp)
    ].copy()
    if pro_hide:
        pro_df = pro_df[~pro_df["_owned"]]
    if pro_ptype == "Patineurs":
        pro_df = pro_df[pro_df["_type"] == "skater"]
    elif pro_ptype == "Gardiens":
        pro_df = pro_df[pro_df["_type"] == "goalie"]
    pro_df = pro_df.sort_values("Valeur", ascending=False, na_position="last")

    if pro_ptype == "Gardiens":
        pro_cols = ["Nom", "Statut", "NHL Team", "Pool Team", "Pos", "Âge", "GP",
                    "Cap Hit", "FA", "Expiry", "Tier", "Valeur",
                    "V", "Moy", "%Arr", "BL"]
    elif pro_ptype == "Patineurs":
        pro_cols = ["Nom", "Statut", "NHL Team", "Pool Team", "Pos", "Âge", "GP",
                    "Cap Hit", "FA", "Expiry", "Tier", "Valeur",
                    "G", "A", "Pts", "+/-", "PPP", "SOG"]
    else:
        pro_cols = ["Nom", "Statut", "NHL Team", "Pool Team", "Pos", "Âge", "GP",
                    "Cap Hit", "FA", "Expiry", "Tier", "Valeur"]

    _show(pro_df, pro_cols, height=min(700, max(150, 45 * len(pro_df) + 40)))
    st.caption(
        f"{len(pro_df)} prospects (≤ {max_age} ans, ≥ {pro_min_gp} GP) "
        f"— {int(pro_df['_owned'].sum()) if not pro_df.empty else 0} déjà possédés"
    )


# ----------------------------------------------------------------------
# Onglets
# ----------------------------------------------------------------------
tab_s, tab_g, tab_d, tab_c, tab_pool, tab_fa, tab_cls, tab_ret, tab_aide = st.tabs(
    ["⚡ Patineurs", "🥅 Gardiens", "🎯 Repêchage et Settings", "🥊 Pool STM",
     "🥇 Classement pool",
     "🔍 Meilleurs joueurs disponibles (ESPN)", "🏆 Classements LNH", "🛠️ Statut joueurs",
     "📐 Comment ça marche ?"])

with tab_s:
    render_tab(
        "skater", "sk", "Pts",
        ["Nom", "Statut", "Dispo", "Tier", "NHL Team", "Pool Team", "Pos", "Âge",
         "GP", "Cap Hit", "Valeur", "Valeur/$M", "Bonus jeun.", "Signing",
         "Expiry", "Clauses",
         "G", "A", "Pts", "+/-", "PIM", "PPP", "SOG", "HIT"],
    )

with tab_g:
    render_tab(
        "goalie", "go", "V",
        ["Nom", "Statut", "Dispo", "Tier", "NHL Team", "Pool Team", "Pos", "Âge",
         "GP", "Cap Hit", "Valeur", "Valeur/$M", "Bonus jeun.", "Signing",
         "Expiry", "Clauses",
         "V", "D", "DPr", "Moy", "%Arr", "BL"],
    )


# ----------------------------------------------------------------------
# Onglet Repêchage
# ----------------------------------------------------------------------
DEFAULT_CAP = 102_000_000


def status_label(s):
    return {"mine": "★ Protégé (moi)", "added": "➕ Ajouté",
            "other": "🔒 Protégé (autre DG)",
            "target": "🎯 Cible", None: "—"}.get(s, "—")


CONF_CATS = [c[0] for c in de.SKATER_CATS] + [c[0] for c in de.GOALIE_CATS]


def color_col(s):
    """Coloration d'une colonne de catégorie : vert (fort) -> rouge (faible).

    Relatif au min/max de la colonne affichée. GAA inversé (bas = mieux).
    Colonnes hors catégories (ex. « Pos ») et cellules NaN : non colorées.
    """
    cat = s.name
    if cat not in de.CAT_DIRECTION:
        return ["" for _ in s]
    higher = de.CAT_DIRECTION[cat]
    vals = s.astype(float)
    vmin, vmax = vals.min(), vals.max()
    if vmin == vmax:
        return ["" for _ in s]
    out = []
    for v in vals:
        if pd.isna(v):
            out.append("")
            continue
        frac = (v - vmin) / (vmax - vmin)
        if not higher:
            frac = 1 - frac          # GAA : bas = bon
        # vert (bon) -> rouge (faible)
        r = int(255 * (1 - frac))
        g = int(180 * frac)
        out.append(f"background-color: rgba({r},{g},80,0.45)")
    return out


def league_cat_bounds(min_gp):
    """Moyenne (mu) et écart-type (sd) par catégorie sur TOUTE la ligue.

    Base identique au calcul de la « Valeur » (z-score) : stats projetées sur
    82 matchs pour les cumulatives (buts, aides…), valeurs brutes pour les taux
    (GAA, SV%), sur les joueurs de la saison courante ayant `gp >= min_gp`.
    Retourne {label: (mu, sd, higher_is_better)}.
    """
    from statistics import mean, pstdev
    bounds = {}
    for cats, ptype in ((de.SKATER_CATS, "skater"), (de.GOALIE_CATS, "goalie")):
        cumulative = (de.SKATER_CUMULATIVE if ptype == "skater"
                      else de.GOALIE_CUMULATIVE)
        pool = [p for p in PLAYERS_BY_ID.values()
                if p.get("type") == ptype and (p.get("gp") or 0) >= min_gp]
        for label, src in cats:
            vals = []
            for p in pool:
                v = p.get(src)
                if v is None:
                    continue
                if src in cumulative:
                    gp = p.get("gp") or 0
                    if gp <= 0:
                        continue
                    v = v / gp * de.PROJECT_GAMES
                vals.append(v)
            if len(vals) >= 2:
                bounds[label] = (mean(vals), pstdev(vals), de.CAT_DIRECTION[label])
    return bounds


def color_by_zscore(bounds, zclip=2.0):
    """Fabrique une fonction de coloration relative à la ligue (z-score).

    Chaque cellule est colorée selon son z-score vs la ligue (`bounds`), mappé
    linéairement de [-zclip, +zclip] vers rouge->vert. La moyenne de la ligue
    (z=0) tombe au milieu ; un joueur au-dessus de la moyenne penche vers le
    vert. GAA inversé via `higher_is_better`. Convient aussi à la ligne
    « Moyenne » : le z du moyen = moyenne des z des joueurs.
    """
    def _col(s):
        cat = s.name
        if cat not in bounds:
            return ["" for _ in s]
        mu, sd, higher = bounds[cat]
        out = []
        for v in s.astype(float):
            if pd.isna(v) or sd == 0:
                out.append("")
                continue
            z = (v - mu) / sd
            if not higher:
                z = -z
            frac = max(0.0, min(1.0, (z + zclip) / (2 * zclip)))
            r = int(255 * (1 - frac))
            g = int(180 * frac)
            out.append(f"background-color: rgba({r},{g},80,0.45)")
        return out
    return _col


_STM_W_DEFAULTS = {
    "skater": {"ppp": 2.0, "plus_minus": 1.5, "hits": 1.25, "goals": 1.0,
               "assists": 1.0, "pim": 1.0, "sog": 1.0},
    "def": {"ppp": 2.0, "plus_minus": 1.5, "hits": 1.25, "goals": 1.0,
            "assists": 1.0, "pim": 1.0, "sog": 1.0},
    "goalie": {"shutouts": 2.0, "wins": 1.0, "gaa": 1.0, "sv_pct": 1.0},
}


def render_draft_tab():
    plan = de.load_plan()   # {player_id: 'mine'/'other'/'target'}

    # --- Réglages (poids, cap, seuil GP) : valeurs effectives ---
    # Les widgets sont rendus en bas de l'onglet (_render_settings_expander).
    # Ici on lit les valeurs courantes depuis st.session_state, initialisées
    # depuis draft_settings.json, afin qu'elles soient disponibles pour le
    # calcul des scores plus bas.
    cfg = de.load_settings()
    _W_DEFAULTS = _STM_W_DEFAULTS
    st.session_state.setdefault("stm_cap_limit", int(cfg.get("cap_limit", DEFAULT_CAP)))
    st.session_state.setdefault("stm_min_gp", int(cfg.get("min_gp", 20)))
    st.session_state.setdefault("stm_youth_w", float(cfg.get("youth_w", 0.15)))
    st.session_state.setdefault("stm_ref_age", int(cfg.get("ref_age", 27)))
    for _section, _wd in _W_DEFAULTS.items():
        for _cat, _dv in _wd.items():
            st.session_state.setdefault(
                f"stm_w_{_section}_{_cat}",
                float(cfg.get(_section, {}).get(_cat, _dv)))

    def _wdict(section):
        return {cat: st.session_state[f"stm_w_{section}_{cat}"]
                for cat in _W_DEFAULTS[section]}

    cap_limit = st.session_state["stm_cap_limit"]
    min_gp = st.session_state["stm_min_gp"]
    youth_w = st.session_state["stm_youth_w"]
    ref_age = st.session_state["stm_ref_age"]
    ws, ws_d, wg = _wdict("skater"), _wdict("def"), _wdict("goalie")

    # Sauvegarde des réglages si un changement a eu lieu (persistance entre sessions)
    new_cfg = {
        "cap_limit": int(cap_limit), "min_gp": int(min_gp),
        "youth_w": float(youth_w), "ref_age": int(ref_age),
        "skater": ws, "def": ws_d, "goalie": wg,
    }
    if new_cfg != cfg:
        de.save_settings(new_cfg)

    _SK_LABELS = [("ppp", "PPP"), ("plus_minus", "+/-"), ("hits", "HIT"),
                  ("goals", "G"), ("assists", "A"), ("pim", "PIM"), ("sog", "SOG")]
    _GO_LABELS = [("shutouts", "SO"), ("wins", "W"), ("gaa", "GAA"), ("sv_pct", "SV%")]

    def _render_settings_expander():
        with st.expander("⚙️ Réglages (poids, cap, seuil GP)", expanded=False):
            st.number_input("Cap salarial ($)", step=1_000_000, format="%d",
                            key="stm_cap_limit")
            st.slider("GP minimum z-score", 1, 60, key="stm_min_gp")
            cj = st.columns(2)
            cj[0].number_input("Poids jeunesse (bonus/an sous l'âge réf.)",
                               0.0, 2.0, step=0.05, key="stm_youth_w")
            cj[1].number_input("Âge de référence", 20, 35, step=1, key="stm_ref_age")
            st.markdown("**Poids attaquants**")
            w1 = st.columns(len(_SK_LABELS))
            for _i, (_cat, _lbl) in enumerate(_SK_LABELS):
                w1[_i].number_input(_lbl, 0.0, 5.0, step=0.05,
                                    key=f"stm_w_skater_{_cat}")
            st.markdown("**Poids défenseurs**")
            wd_cols = st.columns(len(_SK_LABELS))
            for _i, (_cat, _lbl) in enumerate(_SK_LABELS):
                wd_cols[_i].number_input(_lbl, 0.0, 5.0, step=0.05,
                                         key=f"stm_w_def_{_cat}")
            st.markdown("**Poids gardiens**")
            w2 = st.columns(len(_GO_LABELS))
            for _i, (_cat, _lbl) in enumerate(_GO_LABELS):
                w2[_i].number_input(_lbl, 0.0, 5.0, step=0.05,
                                    key=f"stm_w_goalie_{_cat}")


    # --- Calcul des scores ---
    sk = de.compute_scores(players_with_cap("skater"), "skater", ws, min_gp,
                           youth_weight=youth_w, ref_age=ref_age, weights_d=ws_d)
    go = de.compute_scores(players_with_cap("goalie"), "goalie", wg, min_gp,
                           youth_weight=youth_w, ref_age=ref_age)
    de.assign_tiers(sk)
    de.assign_tiers(go)
    by_id = {str(p["playerId"]): p for p in sk + go}

    def player_truth(pid):
        """Infos d'un joueur alignées sur les tableaux Patineurs/Gardiens.

        Sources de vérité identiques aux tableaux principaux :
          - Nom / Pos : stats (recrues incluses via PLAYERS_BY_ID, repli sur
            l'override manuel) ;
          - Cap Hit   : contrats (contract_for, résout les id manuels) ;
          - Valeur / Valeur/$M / Tier : scores (by_id).
        Un joueur non scoré (recrue sans stats ou GP < seuil) garde
        Valeur/Valeur/$M à None — exactement comme dans les tableaux principaux.
        """
        pid = str(pid)
        base = PLAYERS_BY_ID.get(pid, {})
        entry = _STATUS.get(pid, {})
        sc = by_id.get(pid, {})
        c = contract_for(pid)
        return {
            "name": base.get("name") or entry.get("name") or pid,
            "position": base.get("position") or entry.get("position"),
            "cap_hit_value": (c.get("cap_hit_value", 0) if c else 0) or 0,
            "value": sc.get("value"),
            "value_per_m": sc.get("value_per_m"),
            "tier": sc.get("tier", "—"),
        }

    # --- Panneau Mon équipe ---
    mine_ids = [pid for pid, s in plan.items() if s == "mine"]
    added_ids = [pid for pid, s in plan.items() if s == "added"]
    target_ids = [pid for pid, s in plan.items() if s == "target"]

    def cap_sum(ids):
        # Cap Hit depuis les contrats (même source que les tableaux principaux) :
        # inclut les recrues/ajoutés sans stats absents de by_id (ex. McKenna).
        return sum(player_truth(pid)["cap_hit_value"] for pid in ids)

    # Masse salariale = protégés (moi) + ajoutés. Les cibles NE comptent pas.
    cap_total = cap_sum(mine_ids + added_ids)
    remaining = cap_limit - cap_total

    MAX_PROTECTED = 8

    # --- Assigner un statut ---
    st.markdown("**Assigner un statut à un joueur**")
    search_assign = st.text_input(
        "🔎 Rechercher un joueur", key="draft_assign_search",
        placeholder="Tape un nom pour filtrer la liste…")

    # Liste des joueurs assignables, indépendante du tableau ci-dessous :
    # TOUS les joueurs connus (stats + recrues + contractants sans stats), et
    # non seulement les joueurs scorés. Ainsi un joueur peut toujours recevoir
    # un statut même s'il n'est pas scoré (GP < seuil ou absent des stats de la
    # saison chargée) — sinon il disparaîtrait silencieusement du menu.
    assignable = list(PLAYERS_BY_ID.values())
    all_names = {f"{p.get('name')} ({p.get('position') or '—'})": str(p.get("playerId"))
                 for p in sorted(assignable, key=lambda x: (x.get("name") or ""))}
    if search_assign:
        names = {k: v for k, v in all_names.items()
                 if search_assign.lower() in k.lower()}
    else:
        names = all_names

    if not names:
        st.info("Aucun joueur ne correspond à la recherche.")
    else:
        a1, a2, a3 = st.columns([3, 2, 1])
        chosen = a1.selectbox("Joueur", list(names.keys()),
                              key="draft_assign_player")
        new_status = a2.selectbox(
            "Statut",
            ["★ Protégé (moi)", "➕ Ajouté", "🔒 Protégé (autre DG)",
             "🎯 Cible", "— (retirer)"],
            key="draft_assign_status")
        status_map = {"★ Protégé (moi)": "mine", "➕ Ajouté": "added",
                      "🔒 Protégé (autre DG)": "other",
                      "🎯 Cible": "target", "— (retirer)": None}
        if a3.button("Appliquer", width="stretch", key="draft_apply"):
            target_pid = names[chosen]
            target_status = status_map[new_status]
            if (target_status == "mine"
                    and plan.get(target_pid) != "mine"
                    and len(mine_ids) >= MAX_PROTECTED):
                st.error(f"⚠️ Maximum {MAX_PROTECTED} protégés atteint. "
                         "Retire un protégé avant d'en ajouter un autre.")
            else:
                de.set_status(target_pid, target_status)
                st.rerun()

    st.divider()

    # --- Mode d'affichage (contrôlé globalement par le radio de la barre
    # latérale, clé « team_mode ») ---
    st.subheader("📋 Sommaire de mon équipe")
    draft_mode = str(st.session_state.get("team_mode", "🏒 Repêchage")).startswith("🏒")

    # --- Compteur de slots par position (Protégés + Cibles) ---
    # Roster : 7 attaquants + 4 défenseurs + 2 gardiens + 6 slots libres
    # = 19 joueurs au maximum (minimum 16).
    SLOTS = {"F": 7, "D": 4, "G": 2}
    FREE_SLOTS = 6
    MAX_ROSTER = sum(SLOTS.values()) + FREE_SLOTS   # 19
    MIN_ROSTER = 16

    def pos_group(pos):
        pos = (pos or "").upper()
        if pos == "G":
            return "G"
        if pos == "D":
            return "D"
        return "F"

    counts = {"F": 0, "D": 0, "G": 0}
    for pid in mine_ids + added_ids + target_ids:
        counts[pos_group(player_truth(pid)["position"])] += 1
    total_sel = counts["F"] + counts["D"] + counts["G"]
    starters = sum(min(counts[g], SLOTS[g]) for g in SLOTS)
    bench = max(0, total_sel - starters)

    # Moy du budget restant par joueur qu'il reste à ajouter (repêchage).
    # Dénominateur = slots vides jusqu'au roster MAX (19) − (protégés + ajoutés).
    # Les cibles ne comptent pas (ni dans le cap, ni comme slots occupés).
    roster_now = len(mine_ids) + len(added_ids)
    slots_to_fill = MAX_ROSTER - roster_now
    avg_per_slot = remaining / slots_to_fill if slots_to_fill > 0 else None

    # Ligne unique compacte : protégés/cibles/cap + slots
    over = " ⚠️" if len(mine_ids) > MAX_PROTECTED else ""
    cap_color = "red" if remaining < 0 else "gray"
    avg_html = ""
    if draft_mode:
        if avg_per_slot is not None:
            avg_html = (f" · <b>Moy/joueur restant:</b> "
                        f"${avg_per_slot:,.0f} <span style='color:gray'>"
                        f"({slots_to_fill} slot{'s' if slots_to_fill > 1 else ''} "
                        f"jusqu'à {MAX_ROSTER})</span>")
        else:
            avg_html = (" · <b>Moy/joueur restant:</b> — "
                        f"<span style='color:gray'>(0 slot — roster plein à {MAX_ROSTER})</span>")
    roster_color = "red" if roster_now > MAX_ROSTER else "gray"
    st.markdown(
        f"<div style='font-size:0.9rem;line-height:1.6'>"
        f"<b>Protégés:</b> {len(mine_ids)}/{MAX_PROTECTED}{over} · "
        f"<b>Ajoutés:</b> {len(added_ids)} · "
        f"<b>Cibles:</b> {len(target_ids)} · "
        f"<b>F:</b> {counts['F']}/{SLOTS['F']} · "
        f"<b>D:</b> {counts['D']}/{SLOTS['D']} · "
        f"<b>G:</b> {counts['G']}/{SLOTS['G']} · "
        f"<b>Banc:</b> {bench} · "
        f"<span style='color:{roster_color}'><b>Total:</b> {roster_now}/{MAX_ROSTER} "
        f"(min {MIN_ROSTER})</span>  &nbsp;|&nbsp;  "
        f"<b>Cap:</b> ${cap_total:,.0f} / ${cap_limit:,.0f} · "
        f"<span style='color:{cap_color}'><b>Restant:</b> ${remaining:,.0f}</span>"
        f"{avg_html}"
        f"</div>",
        unsafe_allow_html=True,
    )
    if remaining < 0:
        st.error(f"⚠️ Dépassement du cap de ${-remaining:,.0f}")
    if len(mine_ids) > MAX_PROTECTED:
        st.error(f"⚠️ Trop de protégés ({len(mine_ids)}/{MAX_PROTECTED}). "
                 "Retire-en avant le repêchage.")

    # liste des joueurs marqués (repliable — pertinent au repêchage)
    marked = [(pid, s) for pid, s in plan.items()
              if s in ("mine", "added", "target")]
    if marked:
        with st.expander("📑 Mes joueurs au repêchage (protégés + ajoutés + cibles)",
                         expanded=False):
            rows = []
            for pid, s in marked:
                r = player_truth(pid)
                rows.append({
                    "Statut": status_label(s),
                    "Nom": r["name"],
                    "Pos": r["position"],
                    "Cap Hit": r["cap_hit_value"],
                    "Valeur": r["value"],
                    "Valeur/$M": r["value_per_m"],
                })
            mdf = pd.DataFrame(rows).sort_values("Statut")
            st.dataframe(mdf, hide_index=True, width="stretch",
                         column_config={
                             "Cap Hit": st.column_config.NumberColumn(
                                 "Cap Hit", format="$%d"),
                             "Valeur": st.column_config.NumberColumn(
                                 "Valeur", format="%.2f"),
                             "Valeur/$M": st.column_config.NumberColumn(
                                 "Valeur/$M", format="%.2f")})

    # --- Forces & faiblesses de ma sélection (par joueur) ---
    st.markdown("**📊 Forces & faiblesses de ma sélection**")
    st.caption("Stats projetées sur 82 matchs, par joueur (protégés + ajoutés + "
               "cibles). Coloration relative à toute la ligue (z-score, même base "
               "que la Valeur) : vert = au-dessus de la moyenne de la ligue, rouge "
               "= en dessous. GAA : plus bas = mieux. Les joueurs sans stats sont "
               "affichés (—) mais exclus de la ligne Moyenne, comme les cibles. "
               "La ligne **Moyenne (Autres DG)** = moyenne de tous les joueurs "
               "dont la Dispo est « Autre DG ».")

    cat_bounds = league_cat_bounds(min_gp)

    sk_rows, go_rows = [], []
    for pid in mine_ids + added_ids + target_ids:
        p = PLAYERS_BY_ID.get(str(pid))
        gp = (p or {}).get("gp") or 0
        info = player_truth(pid)
        name = f"{info['name']} {status_label(plan.get(str(pid), ''))}"
        is_target = plan.get(str(pid)) == "target"
        # Joueur sans stats (recrue, GP=0 ou absent des stats) : on l'affiche
        # quand même, mais il est exclu de la ligne Moyenne (comme les cibles).
        has_stats = bool(p and gp)
        # Type : source des stats si dispo, sinon déduit de la position.
        ptype = (p or {}).get("type")
        is_goalie = ptype == "goalie" or (
            ptype is None and pos_group(info["position"]) == "G")
        if not is_goalie:
            row = {"Joueur": name, "Pos": info["position"],
                   "_is_target": is_target, "_no_stats": not has_stats}
            for label, src in de.SKATER_CATS:
                v = p.get(src) if has_stats else None
                row[label] = v / gp * 82 if (has_stats and v is not None) else None
            sk_rows.append(row)
        else:
            row = {"Joueur": name, "_is_target": is_target, "_no_stats": not has_stats}
            for label, src in (("W", "wins"), ("SO", "shutouts")):
                v = p.get(src) if has_stats else None
                row[label] = v / gp * 82 if (has_stats and v is not None) else None
            row["GAA"] = p.get("gaa") if has_stats else None
            row["SV%"] = p.get("sv_pct") if has_stats else None
            go_rows.append(row)

    # --- Moyenne des joueurs « Autre DG » (Dispo = Autre DG, statut "other") ---
    # Projetée sur 82 matchs comme les lignes de sélection, pour situer ma
    # sélection par rapport aux joueurs protégés par les autres DG. Les joueurs
    # sans stats (GP=0 ou absents) sont exclus de la moyenne.
    other_ids = [pid for pid, s in plan.items() if s == "other"]
    other_sk_proj, other_go_proj = [], []
    for pid in other_ids:
        p = PLAYERS_BY_ID.get(str(pid))
        gp = (p or {}).get("gp") or 0
        if not (p and gp):
            continue
        info = player_truth(pid)
        ptype = (p or {}).get("type")
        is_goalie = ptype == "goalie" or (
            ptype is None and pos_group(info["position"]) == "G")
        if not is_goalie:
            d = {}
            for label, src in de.SKATER_CATS:
                v = p.get(src)
                d[label] = v / gp * 82 if v is not None else None
            other_sk_proj.append(d)
        else:
            d = {}
            for label, src in (("W", "wins"), ("SO", "shutouts")):
                v = p.get(src)
                d[label] = v / gp * 82 if v is not None else None
            d["GAA"] = p.get("gaa")
            d["SV%"] = p.get("sv_pct")
            other_go_proj.append(d)

    other_sk_avg = (pd.DataFrame(other_sk_proj).mean(numeric_only=True).to_dict()
                    if other_sk_proj else None)
    other_go_avg = (pd.DataFrame(other_go_proj).mean(numeric_only=True).to_dict()
                    if other_go_proj else None)

    def _show_sel_table(rows, cats, extra_cols, other_avg=None):
        df = pd.DataFrame(rows).set_index("Joueur")
        is_target = df.pop("_is_target").astype(bool)
        no_stats = df.pop("_no_stats").astype(bool)
        for c in cats:
            if c not in df.columns:
                df[c] = None
        df = df[extra_cols + cats]
        # ligne moyenne — exclut les cibles et les joueurs sans stats,
        # colorée sur l'échelle ligue
        incl = ~is_target & ~no_stats
        df.loc["Moyenne (hors cibles)"] = df.loc[incl].mean(numeric_only=True)
        # ligne moyenne des joueurs « Autre DG » (comparatif)
        if other_avg:
            df.loc["Moyenne (Autres DG)"] = pd.Series(other_avg)
        styled = df.style.apply(color_by_zscore(cat_bounds), axis=0).format(
            precision=1, na_rep="—")
        st.dataframe(styled, width="stretch")

    sk_labels = [lbl for lbl, _ in de.SKATER_CATS]
    go_labels = [c[0] for c in de.GOALIE_CATS]

    st.markdown("_Patineurs_")
    if sk_rows:
        _show_sel_table(sk_rows, sk_labels, ["Pos"], other_sk_avg)
    else:
        st.info("Aucun patineur sélectionné.")

    st.markdown("_Gardiens_")
    if go_rows:
        _show_sel_table(go_rows, go_labels, [], other_go_avg)
    else:
        st.info("Aucun gardien sélectionné.")

    st.divider()

    _render_settings_expander()


with tab_d:
    render_draft_tab()


# ----------------------------------------------------------------------
# Onglet Confrontations (forces/faiblesses des DG)
# ----------------------------------------------------------------------
def all_players_with_cap():
    out = []
    for p in players:
        q = dict(p)
        c = contract_for(p.get("playerId"))
        q["cap_hit_value"] = c.get("cap_hit_value", 0) if c else 0
        out.append(q)
    return out


def stm_by_id():
    """Scores pondérés selon les réglages du Pool STM (Valeur/Valeur$M/Tier).

    Mêmes réglages (poids, seuil GP, bonus jeunesse) que l'onglet Pool STM,
    lus depuis session_state (initialisés depuis draft_settings.json). Sert au
    tableau « Mon équipe ESPN » déplacé dans l'onglet Confrontations.
    """
    cfg = de.load_settings()
    st.session_state.setdefault("stm_min_gp", int(cfg.get("min_gp", 20)))
    st.session_state.setdefault("stm_youth_w", float(cfg.get("youth_w", 0.15)))
    st.session_state.setdefault("stm_ref_age", int(cfg.get("ref_age", 27)))
    for _section, _wd in _STM_W_DEFAULTS.items():
        for _cat, _dv in _wd.items():
            st.session_state.setdefault(
                f"stm_w_{_section}_{_cat}",
                float(cfg.get(_section, {}).get(_cat, _dv)))

    def _wdict(section):
        return {cat: st.session_state[f"stm_w_{section}_{cat}"]
                for cat in _STM_W_DEFAULTS[section]}

    min_gp = st.session_state["stm_min_gp"]
    youth_w = st.session_state["stm_youth_w"]
    ref_age = st.session_state["stm_ref_age"]
    sk = de.compute_scores(players_with_cap("skater"), "skater", _wdict("skater"),
                           min_gp, youth_weight=youth_w, ref_age=ref_age,
                           weights_d=_wdict("def"))
    go = de.compute_scores(players_with_cap("goalie"), "goalie", _wdict("goalie"),
                           min_gp, youth_weight=youth_w, ref_age=ref_age)
    de.assign_tiers(sk)
    de.assign_tiers(go)
    return {str(p["playerId"]): p for p in sk + go}


def render_my_espn_team():
    plan = de.load_plan()
    mine_ids = [pid for pid, s in plan.items() if s == "mine"]
    draft_mode = str(st.session_state.get("team_mode", "🏒 Repêchage")).startswith("🏒")
    MAX_PROTECTED = 8
    by_id = stm_by_id()

    # --- Mon équipe actuelle (ESPN) : décider Garder / Laisser ---
    _exp_team = st.expander("🏒 Mon équipe ESPN", expanded=True)
    with _exp_team:
        # Joueurs ESPN à moi, reliés à leur playerId NHL via le nom normalisé
        my_espn_norm = {k for k, v in owned.items() if v.get("is_mine")}
        my_current = []
        for p in players:
            if norm_name(p.get("name")) in my_espn_norm:
                my_current.append(p)

        if not my_current:
            st.info("Aucun joueur ESPN trouvé. Clique sur « Update pool (ESPN) » "
                    "dans l'en-tête, ou la jointure par nom n'a pas matché.")
        else:
            st.caption(f"{len(my_current)} joueurs dans ton équipe ESPN. "
                       "Garde (= Protégé) ou laisse (= retourne au repêchage).")

            n_protected = len(mine_ids)

            # --- Alignement On ice : défaut = alignement ESPN réel, en direct ---
            # Chargé une fois par session (par saison) depuis ESPN ; ensuite les
            # toggles manuels tiennent (pour tester des combos) jusqu'au prochain
            # « Resync » ou à la prochaine session. Voir espn_roster.fetch_rosters.
            work_key = f"onice_work_{_espn_effective}"
            live_key = f"live_owned_{_espn_effective}"
            if st.button("🔄 Resync alignement ESPN",
                         help="Recharge les alignements On ice/Banc réels depuis "
                              "ESPN (le mien ET ceux des adversaires) et annule "
                              "tes essais manuels.",
                         key="resync_onice"):
                st.session_state.pop(work_key, None)
                st.session_state.pop(live_key, None)

            if work_key not in st.session_state:
                # Un seul fetch ESPN récupère TOUTES les équipes : on le met en
                # cache de session pour que la confrontation compare des
                # alignements réels (le mien + adversaires), sans appel en plus.
                try:
                    with st.spinner("Chargement des alignements ESPN…"):
                        live_owned, _, _ = er.fetch_rosters(_espn_effective)
                except Exception as _e:
                    st.warning(f"Alignements ESPN en direct indisponibles ({_e}) ; "
                               "utilisation du dernier cache pool.")
                    live_owned = owned
                st.session_state[live_key] = live_owned
                onice_by_norm = {k: bool(v.get("on_ice", True))
                                 for k, v in live_owned.items() if v.get("is_mine")}
                st.session_state[work_key] = {
                    str(p.get("playerId")):
                        bool(onice_by_norm.get(norm_name(p.get("name")), True))
                    for p in my_current
                }
            work_lineup = st.session_state[work_key]

            st.caption(f"{len(my_current)} joueurs. Édite **Align.** (On ice/Bench) "
                       "et **Gardé** directement dans le tableau. "
                       f"Max {MAX_PROTECTED} protégés. "
                       "L'alignement On ice reflète ESPN à l'ouverture.")

            def pos_rank(p):
                pos = (p.get("position") or "").upper()
                if pos == "G":
                    return 3
                if pos == "D":
                    return 2
                return 1

            def build_editable(subset_type, cols_stats):
                rws = []
                for p in sorted(my_current,
                                key=lambda x: (pos_rank(x), x.get("name", ""))):
                    if p.get("type") != subset_type:
                        continue
                    pid = str(p.get("playerId"))
                    info = by_id.get(pid, {})
                    # Cap Hit depuis les contrats (même source que les tableaux
                    # principaux), pas depuis les scores qui excluent les non-scorés.
                    cap = contract_for(pid).get("cap_hit_value", 0) or 0
                    base = {
                        "_id": pid,
                        "On ice": work_lineup.get(pid, True),
                        "Gardé": plan.get(pid) == "mine",
                        "Tier": info.get("tier", "—"),
                        "Nom": p.get("name"),
                        "Statut": statut_for(pid),
                        "Pool Team": pool_abbr(
                            pool_for(p.get("name"))[0]) if pool_for(p.get("name"))[0] else "—",
                        "Pos": p.get("position"),
                        "Âge": int(p["age"]) if str(p.get("age") or "").strip().isdigit() else None,
                        "Cap Hit": cap or None,
                        "GP": p.get("gp"),
                        "Valeur": info.get("value"),
                        "Valeur/$M": info.get("value_per_m"),
                    }
                    for c, src in cols_stats:
                        base[c] = p.get(src)
                    rws.append(base)
                return pd.DataFrame(rws)

            sk_stats = [("G","goals"),("A","assists"),("Pts","points"),
                        ("+/-","plus_minus"),("PIM","pim"),("PPP","ppp"),
                        ("SOG","sog"),("HIT","hits")]
            go_stats = [("V","wins"),("D","losses"),("DPr","ot_losses"),
                        ("Moy","gaa"),("%Arr","sv_pct"),("BL","shutouts")]

            def table_height(n):
                return (n + 1) * 35 + 3

            def col_cfg(stat_cols):
                cfg = {
                    "_id": None,
                    "On ice": st.column_config.CheckboxColumn("🟢 On ice"),
                    "Gardé": st.column_config.CheckboxColumn(
                        "★ Gardé", help="Protéger ce joueur (max 8)",
                        disabled=not draft_mode),
                    "Cap Hit": st.column_config.NumberColumn(
                        "Cap Hit", format="$%d"),
                    "Âge": st.column_config.NumberColumn("Âge", format="%d"),
                    "Valeur": st.column_config.NumberColumn("Valeur", format="%.2f"),
                    "Valeur/$M": st.column_config.NumberColumn(
                        "Valeur/$M", format="%.2f"),
                }
                for col in ("GP", "G", "A", "Pts", "+/-", "PIM", "PPP", "SOG", "HIT",
                "V", "D", "DPr", "BL"):
                    if col in stat_cols:
                        cfg[col] = st.column_config.NumberColumn(col, format="%d")
                return cfg

            def handle_edits(original, edited, label):
                """Compare et applique les changements On ice / Gardé."""
                changed = False
                for i in range(len(edited)):
                    pid = original.iloc[i]["_id"]
                    # Align : essai manuel, gardé en session (pas persisté) ;
                    # ESPN reprend le dessus au Resync / à la prochaine session.
                    new_ice = bool(edited.iloc[i]["On ice"])
                    old_ice = bool(original.iloc[i]["On ice"])
                    if new_ice != old_ice:
                        work_lineup[pid] = new_ice
                        st.session_state[work_key] = work_lineup
                        changed = True
                    # Gardé (seulement en mode repêchage)
                    if draft_mode:
                        new_keep = bool(edited.iloc[i]["Gardé"])
                        old_keep = bool(original.iloc[i]["Gardé"])
                        if new_keep != old_keep:
                            if new_keep:
                                # respecte la limite de 8
                                if len([s for s in de.load_plan().values()
                                        if s == "mine"]) >= MAX_PROTECTED:
                                    st.warning(f"Max {MAX_PROTECTED} protégés atteint "
                                               f"({label}).")
                                else:
                                    de.set_status(pid, "mine")
                                    changed = True
                            else:
                                de.set_status(pid, None)
                                work_lineup.pop(pid, None)
                                st.session_state[work_key] = work_lineup
                                changed = True
                return changed

            # En mode Saison, la colonne « Gardé » (protection de repêchage)
            # n'a pas de sens : on la masque en la retirant de l'ordre des
            # colonnes (Streamlit n'affiche que les colonnes de column_order).
            keep_col = ["Gardé"] if draft_mode else []
            order_cols = ["On ice"] + keep_col + ["Tier", "Nom", "Statut",
                          "Pool Team", "Pos", "Âge", "Cap Hit", "GP",
                          "Valeur", "Valeur/$M"]

            sk_df = build_editable("skater", sk_stats)
            if not sk_df.empty:
                st.markdown("**🏒 Patineurs**")
                ed = st.data_editor(
                    sk_df, hide_index=True, width="stretch",
                    height=table_height(len(sk_df)),
                    column_order=order_cols + [c[0] for c in sk_stats],
                    column_config=col_cfg([c[0] for c in sk_stats]),
                    disabled=["Tier", "Nom", "Statut", "Pool Team", "Pos", "Âge",
                              "Cap Hit", "GP", "Valeur", "Valeur/$M"] + [c[0] for c in sk_stats],
                    key="edit_sk",
                )
                if handle_edits(sk_df, ed, "patineurs"):
                    st.rerun()

            go_df = build_editable("goalie", go_stats)
            if not go_df.empty:
                st.markdown("**🥅 Gardiens**")
                ed = st.data_editor(
                    go_df, hide_index=True, width="stretch",
                    height=table_height(len(go_df)),
                    column_order=order_cols + [c[0] for c in go_stats],
                    column_config=col_cfg([c[0] for c in go_stats]),
                    disabled=["Tier", "Nom", "Statut", "Pool Team", "Pos", "Âge",
                              "Cap Hit", "GP", "Valeur", "Valeur/$M"] + [c[0] for c in go_stats],
                    key="edit_go",
                )
                if handle_edits(go_df, ed, "gardiens"):
                    st.rerun()


def render_pool_cap_summary():
    # --- Cap Hit total par équipe de pool ---
    with st.expander("💰 Cap Hit total par équipe de pool", expanded=False):
        cap_df = pool_cap_summary()
        if cap_df.empty:
            st.info("Aucune donnée de pool. Clique sur « 🏒 Pool » dans l'en-tête.")
        else:
            st.dataframe(
                cap_df, hide_index=True, width="stretch",
                column_config={
                    "Cap Hit total": st.column_config.NumberColumn(
                        "Cap Hit total", format="$%d")
                },
            )


def _conf_setup():
    """Contrôle commun (filtre On ice) + agrégation par équipe.

    Retourne un dict de contexte partagé par les sections Confrontation, ou None
    si aucune donnée. Mes toggles On ice de session priment sur ESPN.
    """
    if not owned:
        st.info("Aucune donnée de pool. Clique sur « 🏒 Pool » dans l'en-tête "
                "pour récupérer les rosters ESPN.")
        return None

    # --- Alignements On ice : mes essais de session priment sur ESPN ---
    # work_lineup (session, keyé par pid) reflète mes toggles du tableau « Mon
    # équipe ESPN » ci-dessus ; on le fusionne dans une copie de `owned` (keyé
    # par nom) pour que le calcul de confrontation respecte MON alignement.
    only_onice = st.checkbox(
        "🟢 Ne compter que les joueurs On ice (alignements partants)",
        value=True, key="conf_onice",
        help="Décoche un joueur On ice dans « Mon équipe ESPN » ci-dessus pour "
             "le retirer de tes totaux et voir l'effet sur la confrontation. "
             "Les adversaires utilisent leur alignement du dernier refresh pool.")
    # Base = alignements ESPN live mis en cache par « Mon équipe ESPN » (toutes
    # les équipes), sinon le cache pool du dernier refresh. Mes toggles de
    # session (work_lineup, keyé par pid) priment ensuite sur MON équipe.
    base_owned = st.session_state.get(f"live_owned_{_espn_effective}", owned)
    work_key = f"onice_work_{_espn_effective}"
    work_lineup = st.session_state.get(work_key, {})
    _norm_by_pid = {str(p.get("playerId")): norm_name(p.get("name")) for p in players}
    _onice_over = {_norm_by_pid[pid]: bool(v)
                   for pid, v in work_lineup.items() if pid in _norm_by_pid}
    owned_eff = {}
    for k, v in base_owned.items():
        vv = dict(v)
        if k in _onice_over:
            vv["on_ice"] = _onice_over[k]
        owned_eff[k] = vv

    # Confrontation = totaux RÉELS (production réelle), avec remplissage médian
    # pour les joueurs sans échantillon (gp<=5). Aucun seuil GP à régler ici.
    # Dataset choisi par critère par joueur (live vs dernière saison complète),
    # partagé avec le journal pour rester cohérent.
    conf_players, _conf_src = ml.select_conf_players(owned_eff)
    if _conf_src == "archived":
        st.caption("📊 Confrontation basée sur la **dernière saison complète** "
                   "(la saison en cours n'a pas encore assez d'échantillon).")
    teams, is_mine = de.aggregate_by_team(
        conf_players, owned_eff, respect_on_ice=only_onice)
    if not teams:
        st.info("Pas assez de données. Lance les updates (stats + pool).")
        return None

    my_team = next((t for t, m in is_mine.items() if m), None)
    # min_gp fixe (20) réservé au z-score des classements DG (_render_conf_league),
    # indépendant du modèle de confrontation ci-dessus.
    return {"min_gp": 20, "only_onice": only_onice, "owned_eff": owned_eff,
            "teams": teams, "is_mine": is_mine, "my_team": my_team}


def _render_conf_league(ctx):
    """Classements de DG + tableau croisé Forces & faiblesses."""
    teams, is_mine = ctx["teams"], ctx["is_mine"]
    min_gp, only_onice, owned_eff = ctx["min_gp"], ctx["only_onice"], ctx["owned_eff"]

    # --- Classement des DG par Valeur et Valeur/$M ---
    # On agrège la Valeur (z-score) et le cap de chaque DG via les joueurs scorés.
    sk_sc = de.compute_scores(players_with_cap("skater"), "skater", min_gp=min_gp)
    go_sc = de.compute_scores(players_with_cap("goalie"), "goalie", min_gp=min_gp)
    score_by_id = {str(p["playerId"]): p for p in sk_sc + go_sc}

    dg_value = {}   # team -> somme des Valeurs
    dg_cap = {}     # team -> somme des caps
    for p in players:
        entry = owned_eff.get(norm_name(p.get("name")))
        if not entry:
            continue
        team = entry.get("pool_team")
        # Cap Hit : TOUJOURS tout le roster (banc/IR inclus), jamais filtré par
        # On ice ni par la présence d'un score — le cap compte pour l'équipe
        # entière, peu importe l'alignement.
        c = contract_for(p.get("playerId"))
        dg_cap[team] = dg_cap.get(team, 0) + (c.get("cap_hit_value", 0) if c else 0)
        # Valeur : production des joueurs scorés, respecte le filtre On ice.
        if only_onice and not entry.get("on_ice", True):
            continue
        sc = score_by_id.get(str(p.get("playerId")))
        if not sc:
            continue
        dg_value[team] = dg_value.get(team, 0.0) + (sc.get("value") or 0)

    if dg_value:
        rank_val = sorted(dg_value.items(), key=lambda x: x[1], reverse=True)
        # Valeur par million de cap (efficience), plancher cap 1M
        dg_vpm = {t: dg_value[t] / (max(dg_cap.get(t, 0), 1_000_000) / 1_000_000)
                  for t in dg_value}
        rank_vpm = sorted(dg_vpm.items(), key=lambda x: x[1], reverse=True)

        def fmt_team(t):
            return t + (" ★" if is_mine.get(t) else "")

        cc1, cc2 = st.columns(2)
        with cc1:
            st.markdown("**🏆 Classement par Valeur totale**")
            best = rank_val[0]; worst = rank_val[-1]
            st.success(f"Meilleur : {fmt_team(best[0])} ({best[1]:.1f})")
            st.error(f"Pire : {fmt_team(worst[0])} ({worst[1]:.1f})")
            my_rank = next((i + 1 for i, (t, _) in enumerate(rank_val)
                            if is_mine.get(t)), None)
            if my_rank:
                st.caption(f"Mon rang : {my_rank}/{len(rank_val)}")
        with cc2:
            st.markdown("**💲 Classement par Valeur/$M (efficience)**")
            best = rank_vpm[0]; worst = rank_vpm[-1]
            st.success(f"Meilleur : {fmt_team(best[0])} ({best[1]:.2f})")
            st.error(f"Pire : {fmt_team(worst[0])} ({worst[1]:.2f})")
            my_rank = next((i + 1 for i, (t, _) in enumerate(rank_vpm)
                            if is_mine.get(t)), None)
            if my_rank:
                st.caption(f"Mon rang : {my_rank}/{len(rank_vpm)}")

        with st.expander("Voir le classement complet des DG", expanded=False):
            rrows = []
            for t in dg_value:
                rrows.append({
                    "DG": fmt_team(t),
                    "Valeur totale": round(dg_value[t], 1),
                    "Cap total": dg_cap.get(t, 0),
                    "Valeur/$M": round(dg_vpm[t], 2),
                })
            rdf = pd.DataFrame(rrows).sort_values("Valeur totale", ascending=False)
            st.dataframe(rdf, hide_index=True, width="stretch",
                         column_config={"Cap total": st.column_config.NumberColumn(
                             "Cap total", format="$%d")})

    st.divider()

    # --- Tableau croisé DG x catégories ---
    st.subheader("📊 Forces & faiblesses par DG")
    st.caption("Stats projetées sur 82 matchs, cumulées par équipe. "
               "Vert = fort dans la catégorie, rouge = faible. "
               "GAA : plus bas = mieux. "
               + ("Joueurs **On ice** seulement." if only_onice
                  else "**Tout le roster** (banc inclus)."))

    rows = []
    for team, cats in teams.items():
        row = {"DG": team + (" ★" if is_mine.get(team) else "")}
        for cat in CONF_CATS:
            row[cat] = cats.get(cat)
        rows.append(row)
    cdf = pd.DataFrame(rows).set_index("DG")

    # Coloration par catégorie (vert haut / rouge bas), GAA inversé
    styled = cdf.style.apply(color_col, axis=0).format(precision=1)
    st.dataframe(styled, width="stretch", height=420)


def _matchup_compare(my_team, opp, teams):
    """DataFrame stylé + décompte de catégories pour my_team vs opp.

    Comparaison sur les totaux de saison (dict `teams`). Retourne
    (styled_df, my_wins, opp_wins).
    """
    mine_cats = teams.get(my_team, {})
    opp_cats = teams.get(opp, {})

    comp_rows = []
    my_wins = opp_wins = 0
    for cat in CONF_CATS:
        mv = mine_cats.get(cat)
        ov = opp_cats.get(cat)
        if mv is None or ov is None:
            winner = "—"
        else:
            higher = de.CAT_DIRECTION[cat]
            if mv == ov:
                winner = "="
            elif (mv > ov) == higher:
                winner = "moi"; my_wins += 1
            else:
                winner = "adv"; opp_wins += 1
        comp_rows.append({"Catégorie": cat, my_team: mv, opp: ov,
                          "Gagnant": winner})
    comp = pd.DataFrame(comp_rows).set_index("Catégorie")

    def hl(row):
        w = row["Gagnant"]
        styles = ["", "", ""]
        if w == "moi":
            styles[0] = "background-color: rgba(0,180,80,0.5)"
        elif w == "adv":
            styles[1] = "background-color: rgba(0,180,80,0.5)"
        return styles

    styled = (comp[[my_team, opp, "Gagnant"]].style
              .apply(hl, axis=1).format(precision=1, subset=[my_team, opp]))
    return styled, my_wins, opp_wins


def _render_matchup_col(col, title, my_team, opp, teams):
    """Rend un tableau de confrontation (une colonne) pour un adversaire auto."""
    with col:
        st.markdown(f"**{title}**")
        if not opp:
            st.info("Aucune confrontation programmée.")
            return
        if opp not in teams:
            st.warning(f"Adversaire « {opp} » sans données de possession.")
            return
        st.caption(f"vs **{opp}**")
        styled, my_wins, opp_wins = _matchup_compare(my_team, opp, teams)
        st.dataframe(styled, width="stretch", height=440)
        if my_wins > opp_wins:
            st.success(f"Tu gagnerais {my_wins}–{opp_wins}")
        elif opp_wins > my_wins:
            st.error(f"Tu perdrais {my_wins}–{opp_wins}")
        else:
            st.info(f"Égalité {my_wins}–{opp_wins}")


def _render_conf_vs_opponent(ctx):
    """Confrontation directe : matchup en cours + semaine suivante, côte à côte.

    Les adversaires suivent automatiquement le calendrier H2H ESPN (aucune
    sélection manuelle). Mode Saison uniquement.
    """
    teams, my_team = ctx["teams"], ctx["my_team"]
    st.subheader("🥊 Moi vs un adversaire")
    if not my_team:
        st.warning("Ton équipe n'est pas identifiée (vérifie ESPN_TEAM_ID).")
        return

    sched = espn_db.get("schedule") or {}
    my_id = espn_db.get("my_team_id")
    cur = sched.get("current_period")
    if cur is None or not sched.get("matchups"):
        st.info("Calendrier des matchups ESPN indisponible. Clique sur "
                "« 🏒 Pool » dans l'en-tête pour rafraîchir les rosters.")
        return

    opp_cur = er.opponent_for(espn_db, my_id, cur)
    opp_next = er.opponent_for(espn_db, my_id, cur + 1)

    c1, c2 = st.columns(2)
    _render_matchup_col(c1, f"📅 Matchup en cours (sem. {cur})",
                        my_team, opp_cur, teams)
    _render_matchup_col(c2, f"⏭️ Semaine suivante (sem. {cur + 1})",
                        my_team, opp_next, teams)

    _render_matchup_log_history()


_WINNER_LBL = {"mine": "moi", "opp": "adv", "tie": "égalité", None: "—"}


def _render_matchup_log_history():
    """Historique du journal des confrontations : prédiction vs résultat réel.

    Lecture seule ; le journal est alimenté par le job quotidien
    (matchup_log.record). Sert à comparer prédictions et réalité pour ajuster.
    """
    log = ml.load_log()
    sdata = log.get("seasons", {}).get(str(_espn_effective), {})
    history = sdata.get("history", [])
    cur = sdata.get("current") or {}
    cur_inj = cur.get("injury_events", [])
    if not history and not cur_inj:
        return

    with st.expander("📒 Journal des confrontations (prédiction vs réel)",
                     expanded=False):
        st.caption("Alimenté automatiquement par le job quotidien. La prédiction "
                   "est basée sur les totaux de saison ; le résultat réel vient "
                   "du pointage H2H ESPN de fin de semaine.")

        if cur_inj:
            st.markdown(f"**🚑 Blessures cette semaine (sem. {cur.get('period')})**")
            for ev in cur_inj:
                who = "🟦 moi" if ev["team"] == "mine" else "🟥 adv"
                st.write(f"- {who} · **{ev['name']}** → {ev.get('to') or 'blessé'} "
                         f"({ev.get('date')})")

        if history:
            rows = []
            for h in reversed(history):
                pred = h.get("prediction") or {}
                act = h.get("actual") or {}
                hit = h.get("predicted_correctly")
                rows.append({
                    "Sem.": h.get("period"),
                    "Adversaire": h.get("opponent"),
                    "Prédit": f"{pred.get('my_wins','?')}–{pred.get('opp_wins','?')} "
                              f"({_WINNER_LBL.get(pred.get('predicted_winner'))})",
                    "Réel": (f"{act.get('my_wins','?')}–{act.get('opp_wins','?')} "
                             f"({_WINNER_LBL.get(act.get('winner'))})"
                             if act else "—"),
                    "✓": "✅" if hit else ("❌" if hit is False else "—"),
                    "Blessures": len(h.get("injuries", [])),
                })
            st.dataframe(pd.DataFrame(rows).set_index("Sem."),
                         width="stretch")
            hits = [h for h in history if h.get("predicted_correctly") is not None]
            if hits:
                ok = sum(1 for h in hits if h["predicted_correctly"])
                st.caption(f"Prédictions correctes : {ok}/{len(hits)} "
                           f"({100*ok/len(hits):.0f} %)")


def render_conf_tab():
    render_my_espn_team()
    st.divider()
    ctx = _conf_setup()
    if ctx:
        # « Moi vs un adversaire » suit le calendrier H2H : n'a de sens qu'en
        # mode Saison (pas de matchups en Repêchage) — section cachée sinon.
        draft_mode = str(st.session_state.get("team_mode", "🏒 Repêchage")).startswith("🏒")
        if not draft_mode:
            _render_conf_vs_opponent(ctx)
            st.divider()
        _render_conf_league(ctx)
    st.divider()
    render_pool_cap_summary()


with tab_c:
    render_conf_tab()

with tab_fa:
    render_fa_tab()


# ----------------------------------------------------------------------
# Onglet Classements LNH — API publique api-web.nhle.com
# ----------------------------------------------------------------------
STANDINGS_URL = "https://api-web.nhle.com/v1/standings/now"
_DIV_FR = {"Atlantic": "Atlantique", "Metropolitan": "Métropolitaine",
           "Central": "Centrale", "Pacific": "Pacifique"}
_CONF_FR = {"Eastern": "Est", "Western": "Ouest"}
_CONF_DIVS = {"Eastern": ["Atlantic", "Metropolitan"],
              "Western": ["Central", "Pacific"]}


@st.cache_data(ttl=1800, show_spinner="Chargement des classements LNH…")
def fetch_nhl_standings():
    import requests
    r = requests.get(STANDINGS_URL, timeout=15)
    r.raise_for_status()
    rows = []
    for t in r.json().get("standings", []):
        name = t.get("teamName", {})
        gp = t.get("gamesPlayed", 0)
        streak = f"{t.get('streakCode', '')}{t.get('streakCount', '')}"
        rows.append({
            "Logo": t.get("teamLogo"),
            "Équipe": (f"{t['clinchIndicator']} - " if t.get("clinchIndicator") else "")
                      + (name.get("fr") or name.get("default", "")),
            "Abr.": t.get("teamAbbrev", {}).get("default", ""),
            "PJ": gp,
            "V": t.get("wins", 0),
            "D": t.get("losses", 0),
            "DP": t.get("otLosses", 0),
            "PTS": t.get("points", 0),
            "%PTS": t.get("pointPctg", 0.0),
            "VR": t.get("regulationWins", 0),
            "VRP": t.get("regulationPlusOtWins", 0),
            "BP": t.get("goalFor", 0),
            "BC": t.get("goalAgainst", 0),
            "DIFF": t.get("goalDifferential", 0),
            "Domicile": f"{t.get('homeWins', 0)}-{t.get('homeLosses', 0)}-{t.get('homeOtLosses', 0)}",
            "Étranger": f"{t.get('roadWins', 0)}-{t.get('roadLosses', 0)}-{t.get('roadOtLosses', 0)}",
            "10 derniers": f"{t.get('l10Wins', 0)}-{t.get('l10Losses', 0)}-{t.get('l10OtLosses', 0)}",
            "Séquence": streak,
            "_conf": t.get("conferenceName", ""),
            "_div": t.get("divisionName", ""),
            "_conf_seq": t.get("conferenceSequence", 99),
            "_div_seq": t.get("divisionSequence", 99),
            "_lg_seq": t.get("leagueSequence", 99),
            "_wc_seq": t.get("wildcardSequence", 0),
        })
    date = (r.json().get("standings") or [{}])[0].get("date", "")
    return pd.DataFrame(rows), date


_STANDINGS_COLS = ["Rang", "Logo", "Équipe", "PJ", "V", "D", "DP", "PTS", "%PTS",
                   "VR", "VRP", "BP", "BC", "DIFF", "Domicile", "Étranger",
                   "10 derniers", "Séquence"]


def _show_standings(df, rank_col, playoff_cut=None):
    """Affiche un tableau de classement trié par `rank_col`.
    `playoff_cut` : nb d'équipes en position de séries (surlignées)."""
    view = df.sort_values(rank_col).reset_index(drop=True)
    view.insert(0, "Rang", range(1, len(view) + 1))
    view = view[_STANDINGS_COLS]

    def _hl(row):
        if playoff_cut and row["Rang"] <= playoff_cut:
            return ["background-color: rgba(46, 160, 67, 0.15)"] * len(row)
        return [""] * len(row)

    styled = view.style.apply(_hl, axis=1).format({"%PTS": "{:.3f}", "DIFF": "{:+d}"})
    st.dataframe(
        styled, hide_index=True, width="stretch",
        height=38 + 35 * len(view),
        column_config={
            "Logo": st.column_config.ImageColumn("", width="small"),
            "Rang": st.column_config.NumberColumn("#", width="small"),
        },
    )


def render_standings_tab():
    st.markdown("### 🏆 Classements de la LNH")
    try:
        df, date = fetch_nhl_standings()
    except Exception as e:
        st.error(f"Impossible de récupérer les classements LNH : {e}")
        return
    if df.empty:
        st.info("Aucun classement disponible pour le moment.")
        return

    c1, c2 = st.columns([4, 1])
    view = c1.radio(
        "Vue", ["Section (division)", "Quatrième as (wild card)", "Conférence", "Ligue"],
        horizontal=True, key="standings_view", label_visibility="collapsed")
    if c2.button("🔄 Rafraîchir", key="standings_refresh"):
        fetch_nhl_standings.clear()
        st.rerun()

    if view.startswith("Section"):
        for conf, divs in _CONF_DIVS.items():
            st.markdown(f"#### Conférence de l'{_CONF_FR[conf]}")
            for div in divs:
                st.markdown(f"**Section {_DIV_FR[div]}**")
                _show_standings(df[df["_div"] == div], "_div_seq", playoff_cut=3)
    elif view.startswith("Quatrième"):
        for conf, divs in _CONF_DIVS.items():
            st.markdown(f"#### Conférence de l'{_CONF_FR[conf]}")
            cdf = df[df["_conf"] == conf]
            for div in divs:
                st.markdown(f"**Section {_DIV_FR[div]}** — top 3")
                top = cdf[(cdf["_div"] == div) & (cdf["_div_seq"] <= 3)]
                _show_standings(top, "_div_seq", playoff_cut=3)
            st.markdown("**Quatrièmes as**")
            wc = cdf[cdf["_wc_seq"] > 0]
            _show_standings(wc, "_wc_seq", playoff_cut=2)
    elif view == "Conférence":
        for conf in _CONF_DIVS:
            st.markdown(f"#### Conférence de l'{_CONF_FR[conf]}")
            _show_standings(df[df["_conf"] == conf], "_conf_seq")
    else:
        _show_standings(df, "_lg_seq")

    st.caption(
        f"Source : api-web.nhle.com — classement du {date} (cache 30 min). "
        "PJ = parties jouées · DP = défaites en prolongation/tirs · %PTS = % de points · "
        "VR = victoires en temps réglementaire · VRP = VR + prolongation · "
        "BP/BC = buts pour/contre · Indicateurs : x = séries, y = section, "
        "p = trophée Presidents, z = conférence, e = éliminé. "
        "Zone verte = position de séries."
    )


with tab_cls:
    render_standings_tab()


# ----------------------------------------------------------------------
# Onglet Classement pool — classement de la ligue ESPN
# ----------------------------------------------------------------------
_STREAK_LBL = {"WIN": "V", "LOSS": "D", "TIE": "N"}


def _pool_category_records(sched):
    """Bilan V-D-N par catégorie et par équipe, semaines TERMINÉES seulement.

    Dérivé des résultats H2H réels (schedule['results']) : pour chaque période
    antérieure à la période courante, chaque catégorie gagnée/perdue/nulle.
    Retourne {team_id: {'cats': {cat: [v, d, n]}, 'matchups': [v, d, n]}}.
    """
    cur = sched.get("current_period") or 0
    out = {}
    for pkey, pr in (sched.get("results") or {}).items():
        try:
            if int(pkey) >= int(cur):
                continue
        except (TypeError, ValueError):
            continue
        for tid, cats in (pr.get("teams") or {}).items():
            if not cats:
                continue
            rec = out.setdefault(str(tid), {"cats": {}, "matchups": [0, 0, 0]})
            won = lost = 0
            for cat, info in cats.items():
                res = (info or {}).get("result")
                idx = {"WIN": 0, "LOSS": 1, "TIE": 2}.get(res)
                if idx is None:
                    continue
                rec["cats"].setdefault(cat, [0, 0, 0])[idx] += 1
                won += idx == 0
                lost += idx == 1
            rec["matchups"][0 if won > lost else 1 if lost > won else 2] += 1
    return out


def render_pool_standings_tab():
    st.markdown("### 🥇 Classement du pool (ESPN)")
    sched = espn_db.get("schedule") or {}
    standings = sched.get("standings") or {}
    teams = standings.get("teams") or []
    my_id = str(espn_db.get("my_team_id", ""))
    if not teams:
        st.info("Classement ESPN pas encore disponible : il sera récupéré à la "
                "prochaine mise à jour du pool (bouton de la barre latérale ou "
                "réouverture de l'app).")
        return

    playoff_cut = standings.get("playoff_team_count")
    rows = []
    for t in teams:
        streak = ""
        if t.get("streak_length") and t.get("streak_type") in _STREAK_LBL:
            streak = f"{_STREAK_LBL[t['streak_type']]}{t['streak_length']}"
        rows.append({
            "_mine": t.get("team_id") == my_id,
            "_seed": t.get("playoff_seed"),
            "Logo": t.get("logo"),
            "Équipe": (t.get("name") or "") + (" ★" if t.get("team_id") == my_id else ""),
            "V": t.get("wins"),
            "D": t.get("losses"),
            "N": t.get("ties"),
            "%": t.get("percentage"),
            "Retard": t.get("games_back"),
            "Série": streak,
        })
    df = pd.DataFrame(rows)
    # Rang ESPN (playoffSeed) ; à défaut, tri par % de victoires.
    if df["_seed"].notna().all() and (df["_seed"] > 0).all():
        df = df.sort_values("_seed")
    else:
        df = df.sort_values(["%", "V"], ascending=False, na_position="last")
    df = df.reset_index(drop=True)
    df.insert(0, "Rang", range(1, len(df) + 1))

    def _hl(row):
        if row["_mine"]:
            return [f"background-color: {COLOR_MINE}"] * len(row)
        if playoff_cut and row["Rang"] <= playoff_cut:
            return ["background-color: rgba(46, 160, 67, 0.15)"] * len(row)
        return [""] * len(row)

    shown = ["Rang", "Logo", "Équipe", "V", "D", "N", "%", "Retard", "Série"]
    styled = df.style.apply(_hl, axis=1).format(
        {"%": lambda v: f"{v:.3f}" if pd.notna(v) else "—",
         "Retard": lambda v: f"{v:g}" if pd.notna(v) else "—"})
    st.dataframe(styled, hide_index=True, width="stretch",
                 height=38 + 35 * len(df), column_order=shown,
                 column_config={
                     "Logo": st.column_config.ImageColumn("", width="small"),
                     "Rang": st.column_config.NumberColumn("#", width="small"),
                 })
    cap = "Classement officiel ESPN (V-D-N tel que compté par la ligue)."
    if playoff_cut:
        cap += f" En vert : les {playoff_cut} places de séries."
    cap += " En bleu : mon équipe."
    if espn_db.get("updated_at"):
        cap += f" Mis à jour {fmt_age(espn_db['updated_at'])}."
    st.caption(cap)

    # --- Bilan par catégorie --------------------------------------------
    recs = _pool_category_records(sched)
    if not recs:
        return
    st.markdown("#### 📊 Bilan par catégorie (semaines terminées)")
    cat_order = [c for c, _ in de.SKATER_CATS + de.GOALIE_CATS]
    names = {t.get("team_id"): t.get("name") for t in teams}
    crow = []
    for tid, rec in recs.items():
        tot = [sum(v[i] for v in rec["cats"].values()) for i in range(3)]
        m = rec["matchups"]
        row = {
            "_mine": tid == my_id,
            "Équipe": (names.get(tid) or tid) + (" ★" if tid == my_id else ""),
            "Matchups": f"{m[0]}-{m[1]}-{m[2]}",
            "Catégories": f"{tot[0]}-{tot[1]}-{tot[2]}",
            "_cat_w": tot[0],
        }
        for c in cat_order:
            v = rec["cats"].get(c)
            row[c] = f"{v[0]}-{v[1]}-{v[2]}" if v else "—"
        crow.append(row)
    cdf = pd.DataFrame(crow).sort_values("_cat_w", ascending=False)
    cshown = ["Équipe", "Matchups", "Catégories"] + cat_order
    st.dataframe(
        cdf.style.apply(lambda r: [f"background-color: {COLOR_MINE}"
                                   if r["_mine"] else ""] * len(r), axis=1),
        hide_index=True, width="stretch", height=38 + 35 * len(cdf),
        column_order=cshown)
    st.caption("V-D-N par catégorie, recalculé à partir des résultats H2H "
               "réels des semaines terminées (semaine en cours exclue). "
               "« Matchups » : semaines gagnées/perdues/nulles selon le "
               "nombre de catégories remportées.")


with tab_pool:
    render_pool_standings_tab()


# ----------------------------------------------------------------------
# Onglet Statut joueurs — overrides MANUELS (retraités / recrues)
# ----------------------------------------------------------------------
STATUS_LABELS = {"retired": "🔴 Retraité", "rookie": "🟢 Recrue"}
_STATUS_OPTS = ["retired", "rookie"]


def render_status_tab():
    st.markdown("### 🛠️ Statut manuel des joueurs")
    st.caption(
        "Marque un joueur **retraité** (ligne rouge, retiré des tableaux actifs) "
        "ou **recrue** (nouveau joueur absent des stats, injecté comme jouable). "
        "Le statut manuel **prime toujours** sur les données auto."
    )
    if ps.is_official():
        st.success("🌐 Mode **officiel** : tes changements sont persistés "
                   "(commit vers GitHub) et survivent aux redémarrages.")
    elif ps.is_cloud():
        # Sur le Cloud SANS token : la persistance ne marche pas et les modifs
        # seraient perdues au prochain redémarrage. On le signale clairement.
        st.error(
            "⚠️ **Persistance désactivée** — tu es sur le web mais le secret "
            "`GITHUB_TOKEN` est absent. Tes changements seront **perdus** au "
            "prochain redémarrage. Ajoute `GITHUB_TOKEN` dans "
            "**Settings → Secrets** de l'app Streamlit Cloud pour activer le "
            "mode officiel."
        )
    else:
        st.info("🧪 Mode **test local** : tes changements vont dans "
                "`player_status.local.json` (gitignoré) et ne touchent pas la "
                "référence en ligne.")

    status_data = ps.load_status()
    by_id = {str(p.get("playerId")): p for p in players}

    def _name_of(pid, e):
        p = by_id.get(pid, {})
        c = cache.get(pid, {})
        return e.get("name") or p.get("name") or c.get("name") or pid

    def _real_label(rid):
        """« Nom (Pos, Équipe) » d'un vrai joueur NHL, depuis stats ou contrat."""
        p = by_id.get(rid, {})
        c = cache.get(rid, {})
        name = p.get("name") or c.get("name") or rid
        pos = p.get("position") or c.get("pos") or "?"
        team = p.get("team") or "sans équipe"
        return f"{name} ({pos}, {team})"

    def _close_names(name):
        """Vrais joueurs au nom proche (fautes d'orthographe, translittérations)."""
        hits = difflib.get_close_matches(norm_name(name), list(_REAL_ID_BY_NAME),
                                         n=3, cutoff=0.8)
        return [_real_label(_REAL_ID_BY_NAME[h]) for h in hits]

    # ---------------- Vérifications des recrues saisies en libre ----------------
    # Les ids « manual:… » qui matchent un vrai joueur sont fusionnés au
    # chargement ; restent les homonymes confirmés et les recrues sans
    # correspondance (suspectes une fois la saison entamée : faute de frappe ?).
    _homonyms, _unmatched = [], []
    for pid, e in status_data.items():
        if not pid.startswith("manual:"):
            continue
        rid = _REAL_ID_BY_NAME.get(norm_name(e.get("name") or ""))
        if e.get("distinct") and rid:
            _homonyms.append((e.get("name"), _real_label(rid)))
        elif not rid and e.get("status") == "rookie" and SEASON_STARTED:
            _unmatched.append((e.get("name") or pid, _close_names(e.get("name") or "")))
    if _unmatched:
        lines = []
        for name, close in _unmatched:
            hint = f" — vouliez-vous dire {', '.join(close)} ?" if close else ""
            lines.append(f"- **{name}**{hint}")
        st.warning(
            "⚠️ Recrues saisies en libre **toujours sans correspondance** NHL alors "
            "que la saison est commencée (ni stats ni contrat à ce nom). Vérifie "
            "l'orthographe (comme sur NHL.com) : un nom mal écrit ne sera jamais "
            "fusionné et créera un doublon.\n\n" + "\n".join(lines))
    if _homonyms:
        st.info("ℹ️ Homonymes confirmés (gardés séparés du joueur NHL du même "
                "nom) :\n\n" + "\n".join(f"- **{n}** ≠ {r}" for n, r in _homonyms))

    # ---------------- Overrides actuels ----------------
    st.markdown("#### Joueurs avec un statut manuel")
    if not status_data:
        st.info("Aucun statut manuel pour le moment. Ajoute un joueur ci-dessous.")
    else:
        for pid in sorted(status_data, key=lambda k: _name_of(k, status_data[k]).lower()):
            e = status_data[pid]
            p = by_id.get(pid, {})
            c = cache.get(pid, {})
            name = _name_of(pid, e)
            pos = e.get("position") or p.get("position") or c.get("pos") or "—"
            team = e.get("team") or p.get("team") or "—"
            col1, col2, col3 = st.columns([4, 3, 1])
            col1.markdown(f"**{name}** · {pos} · {team}")
            cur = e.get("status")
            new = col2.selectbox(
                "Statut", _STATUS_OPTS,
                index=_STATUS_OPTS.index(cur) if cur in _STATUS_OPTS else 0,
                format_func=lambda s: STATUS_LABELS[s],
                key=f"st_sel_{pid}", label_visibility="collapsed")
            if new != cur:
                ps.set_status(pid, new)
                st.rerun()
            if col3.button("🗑️", key=f"st_del_{pid}",
                           help="Retirer le statut manuel"):
                ps.set_status(pid, None)
                st.rerun()
        n_ret = sum(1 for e in status_data.values() if e.get("status") == "retired")
        n_rk = sum(1 for e in status_data.values() if e.get("status") == "rookie")
        st.caption(f"{n_ret} retraités · {n_rk} recrues")

    st.divider()

    # ---------------- Ajouter un joueur ----------------
    st.markdown("#### ➕ Ajouter un joueur")
    add_mode = st.radio(
        "Source", ["Chercher un joueur connu", "Saisie libre (recrue absente)"],
        horizontal=True, key="st_add_mode", label_visibility="collapsed")

    if add_mode == "Chercher un joueur connu":
        # Joueurs des stats + joueurs sous contrat (recrues potentielles absentes
        # des stats). Le manuel écrase de toute façon les données auto.
        known = {}
        for p in players:
            if p.get("name"):
                known[f"{p['name']} ({p.get('position') or '?'})"] = str(p.get("playerId"))
        _seen = set(known.values())
        for cid, cinfo in cache.items():
            if cinfo.get("name") and cid not in _seen:
                known[f"{cinfo['name']} ({cinfo.get('pos') or '?'}) · contrat"] = cid
        q = st.text_input("🔎 Rechercher un joueur", key="st_add_search",
                          placeholder="Tape un nom…")
        opts = {k: v for k, v in known.items() if q.lower() in k.lower()} if q else {}
        if q and not opts:
            st.info("Aucun joueur ne correspond.")
        elif opts:
            c1, c2, c3 = st.columns([3, 2, 1])
            chosen = c1.selectbox("Joueur", sorted(opts), key="st_add_known")
            status = c2.selectbox("Statut", _STATUS_OPTS,
                                  format_func=lambda s: STATUS_LABELS[s],
                                  key="st_add_known_status")
            if c3.button("Ajouter", width="stretch", key="st_add_known_btn"):
                ps.set_status(opts[chosen], status)
                st.rerun()
    else:
        st.caption("Pour un joueur **absent** des stats ET des contrats "
                   "(ex. recrue tout juste arrivée). Il sera injecté comme jouable.")
        c1, c2, c3 = st.columns([3, 1, 1])
        f_name = c1.text_input("Nom", key="st_free_name",
                               placeholder="Ex. Connor Bedard")
        f_pos = c2.selectbox("Pos", ["C", "LW", "RW", "D", "G"], key="st_free_pos")
        f_team = c3.text_input("Équipe", key="st_free_team", placeholder="Ex. CHI")
        f_status = st.selectbox("Statut", ["rookie", "retired"],
                                format_func=lambda s: STATUS_LABELS[s],
                                key="st_free_status")
        # Contrôle à la saisie : le nom existe-t-il déjà (stats ou contrat) ?
        # Si oui, c'est en principe le même joueur -> statut posé sur son vrai
        # nhl_id (aucun doublon). Seul un homonyme confirmé garde un id manuel.
        f_rid = _REAL_ID_BY_NAME.get(norm_name(f_name)) if f_name.strip() else None
        f_homonym = False
        if f_rid:
            st.warning(f"⚠️ Un joueur NHL porte déjà ce nom : **{_real_label(f_rid)}**. "
                       "Le statut sera posé sur ce joueur, sauf si c'est un homonyme.")
            f_homonym = st.checkbox("C'est un homonyme (un autre joueur)",
                                    key="st_free_homonym")
        elif f_name.strip():
            close = _close_names(f_name)
            if close:
                st.info(f"Nom proche d'un joueur existant : {', '.join(close)}. "
                        "Si c'est lui, utilise « Chercher un joueur connu » "
                        "(sinon un doublon apparaîtra).")
        if st.button("Ajouter", key="st_free_btn"):
            if not f_name.strip():
                st.warning("Entre un nom.")
            elif f_rid and not f_homonym:
                ps.set_status(f_rid, f_status)
                st.rerun()
            else:
                # Id synthétique stable (pas de playerId NHL pour un joueur libre).
                pid = "manual:" + (norm_name(f_name).replace(" ", "-") or "joueur")
                ps.set_status(pid, f_status, name=f_name.strip(), position=f_pos,
                              team=f_team.strip() or None,
                              distinct=True if f_homonym else None)
                st.rerun()


with tab_ret:
    render_status_tab()


# ----------------------------------------------------------------------
# Onglet Aide — explication du z-score
# ----------------------------------------------------------------------
def render_aide_tab():
    st.header("Comment fonctionne le score de valeur ?")

    st.markdown("""
Le score affiché dans les colonnes **Valeur** et **Valeur/$M** est un **z-score composite**.
Voici ce que ça veut dire et comment c'est calculé.
""")

    st.subheader("1. C'est quoi un z-score ?")
    st.markdown("""
Un z-score mesure **à combien d'écarts-types de la moyenne** se trouve un joueur pour une
statistique donnée. Il répond à la question : *est-ce que ce joueur est vraiment meilleur
que la moyenne, et de combien ?*

**Formule :**
""")
    st.latex(r"z = \frac{x - \mu}{\sigma}")
    st.markdown("""
- **x** = la statistique brute du joueur (ex. 35 buts)
- **μ** (mu) = la moyenne de tous les joueurs scorés
- **σ** (sigma) = l'écart-type de tous les joueurs scorés

Un z-score de **+2** signifie que le joueur est 2 écarts-types *au-dessus* de la moyenne
— il fait partie du top ~2 % pour cette stat.
Un z-score de **−1** signifie qu'il est 1 écart-type *en-dessous*.
""")

    st.subheader("2. Exemple concret — les buts")

    data_exemple = {
        "Joueur": ["McDavid", "Girard", "Joueur moyen", "4e trio"],
        "Buts (x)": [64, 12, 24, 6],
        "Moyenne μ": [24, 24, 24, 24],
        "Écart-type σ": [14, 14, 14, 14],
        "z-score buts": ["+2.86", "−0.86", "0.00", "−1.29"],
    }
    st.dataframe(data_exemple, hide_index=True, use_container_width=False)

    st.markdown("""
McDavid à +2.86 est nettement au-dessus ; le joueur moyen est exactement à 0 ;
le 4e trio à −1.29 est sous la moyenne.
""")

    st.subheader("3. Pourquoi combiner plusieurs stats ?")
    st.markdown("""
On calcule un z-score pour **chaque catégorie** (buts, passes, PPP, hits, +/−, etc.),
puis on les **pondère** et on les **additionne** pour obtenir un score unique.

**Exemple avec 3 catégories (poids égaux = 1) :**

| Stat | z-score | Poids |
|------|---------|-------|
| Buts | +1.5    | × 1   |
| PPP  | +2.0    | × 2   |
| Hits | −0.5    | × 1   |

**Score composite = (1.5 × 1) + (2.0 × 2) + (−0.5 × 1) = 6.5**

Les poids permettent de donner plus d'importance aux catégories qui comptent davantage
dans ton pool (ex. PPP pondéré à 2× dans l'onglet *Repêchage et Settings*).
""")

    st.subheader("4. Le seuil GP minimum z-score")
    st.markdown("""
Seuls les joueurs ayant atteint le **GP minimum** fixé entrent dans le calcul de la
moyenne (μ) et de l'écart-type (σ).

**Pourquoi ?** Un joueur qui a joué 3 matchs peut afficher 2 buts en 3 GP
(= 0.67 buts/match), ce qui semblerait fantastique mais n'est pas représentatif.
En l'excluant, on évite qu'il fausse la moyenne de référence et le classement.

> Réglage par défaut : **20 GP**. Tu peux l'ajuster dans l'onglet *Repêchage et Settings*
> ou *Pool STM* selon la phase de saison.
""")

    st.subheader("5. Valeur/$M — l'efficacité salariale")
    st.markdown("""
La colonne **Valeur/$M** divise simplement le score composite par le cap hit du joueur
en millions de dollars :

""")
    st.latex(r"\text{Valeur/\$M} = \frac{\text{Score composite}}{\text{Cap hit (M\$)}}")
    st.markdown("""
Un joueur à **score 8** avec un cap de **2 M$** donne Valeur/$M = **4.0**.
Un joueur à **score 12** avec un cap de **9 M$** donne Valeur/$M = **1.3**.

Le premier est bien meilleur *marché* même s'il a un score brut plus faible.
C'est l'indicateur clé pour juger les contrats dans ton pool.
""")


with tab_aide:
    render_aide_tab()