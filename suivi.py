#!/usr/bin/env python3
"""
Suivi des dépenses BNP Paribas + Revolut via Enable Banking (open banking PSD2).

Commandes :
  python suivi.py banques FR                 # liste les banques disponibles en France
  python suivi.py lier "BNP Paribas" FR      # relie un compte (ouvre un lien d'autorisation bancaire)
  python suivi.py synchro --jours 130        # importe l'historique (sans notification)
  python suivi.py synchro                    # récupère les nouvelles opérations et envoie une notif par ligne
  python suivi.py bilan                      # envoie le bilan de la semaine écoulée (lundi -> dimanche)
  python suivi.py bilan --semaine-en-cours   # bilan de la semaine en cours (pour tester)
  python suivi.py bilan --mois               # bilan du mois en cours (--mois-precedent : mois dernier)
  python suivi.py bilan --mi-mois            # bilan du 1er au 13 du mois en cours
  python suivi.py auto                       # cron Railway : synchro + bilan le lundi + mi-mois le 14 + mensuel le 1er

Configuration : variables d'environnement (Variables Railway, ou .env en local).
Stockage : Postgres si DATABASE_URL est défini (tables préfixées suivi_), sinon SQLite local.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
import time
import uuid
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from zoneinfo import ZoneInfo

import jwt
import requests

API = "https://api.enablebanking.com"
DB_PATH = os.environ.get("SUIVI_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "suivi.db"))
TZ = ZoneInfo(os.environ.get("SUIVI_TZ", "Europe/Paris"))


# ---------------------------------------------------------------- config

def env(name, required=True, default=None):
    val = os.environ.get(name, default)
    if required and not val:
        sys.exit(f"Variable d'environnement manquante : {name} (voir le README, section Configuration)")
    return val


# ---------------------------------------------------------------- Enable Banking client

def reparer_pem(texte):
    """Reconstruit une clé PEM abîmée par un copier-coller : retours à la ligne perdus ou
    remplacés par des espaces, \\n littéraux, guillemets, ou base64 seul sans en-têtes."""
    import re
    t = texte.strip().strip('"').strip("'").replace("\\n", "\n")
    m = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", t, re.S)
    types = [m.group(1)] if m else ["PRIVATE KEY", "RSA PRIVATE KEY"]
    corps = re.sub(r"\s+", "", m.group(2) if m else t)
    lignes = "\n".join(corps[i:i + 64] for i in range(0, len(corps), 64))
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    for type_cle in types:
        pem = ("-----BEGIN %s-----\n%s\n-----END %s-----\n" % (type_cle, lignes, type_cle)).encode()
        try:
            load_pem_private_key(pem, password=None)
            return pem
        except ValueError:
            continue
    sys.exit("EB_PRIVATE_KEY illisible : colle tout le contenu du fichier .pem, "
             "de -----BEGIN à -----END----- inclus.")


class EnableBanking:
    def __init__(self):
        self.app_id = env("EB_APP_ID")
        cle = os.environ.get("EB_PRIVATE_KEY")
        if cle:
            # Contenu du .pem collé dans une variable Railway : on le reconstruit quoi qu'il arrive
            self.private_key = reparer_pem(cle)
        else:
            with open(env("EB_PRIVATE_KEY_PATH"), "rb") as f:
                self.private_key = f.read()

    def _headers(self):
        now = int(time.time())
        token = jwt.encode(
            {"iss": "enablebanking.com", "aud": "api.enablebanking.com", "iat": now, "exp": now + 3600},
            self.private_key,
            algorithm="RS256",
            headers={"kid": self.app_id},
        )
        return {"Authorization": f"Bearer {token}"}

    def get(self, path, params=None):
        r = requests.get(API + path, headers=self._headers(), params=params, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"GET {path} -> {r.status_code}: {r.text[:500]}")
        return r.json()

    def post(self, path, body):
        r = requests.post(API + path, headers=self._headers(), json=body, timeout=60)
        if r.status_code >= 400:
            raise RuntimeError(f"POST {path} -> {r.status_code}: {r.text[:500]}")
        return r.json()

    def transactions(self, account_uid, date_from):
        """Toutes les opérations depuis date_from, en suivant la pagination."""
        params = {"date_from": date_from.isoformat()}
        out = []
        while True:
            data = self.get(f"/accounts/{account_uid}/transactions", params)
            out.extend(data.get("transactions", []))
            key = data.get("continuation_key")
            if not key:
                return out
            params["continuation_key"] = key


# ---------------------------------------------------------------- stockage (Postgres ou SQLite)

SCHEMA = """
CREATE TABLE IF NOT EXISTS suivi_comptes (
    uid TEXT PRIMARY KEY,
    banque TEXT NOT NULL,
    libelle TEXT,
    iban TEXT,
    session_id TEXT,
    valide_jusqu_au TEXT,
    derniere_synchro TEXT
);
CREATE TABLE IF NOT EXISTS suivi_operations (
    cle TEXT PRIMARY KEY,
    compte_uid TEXT NOT NULL,
    date TEXT NOT NULL,
    montant TEXT NOT NULL,
    devise TEXT NOT NULL,
    libelle TEXT,
    contrepartie TEXT,
    brut TEXT,
    vu_le TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS suivi_idx_op_date ON suivi_operations(date);
CREATE TABLE IF NOT EXISTS suivi_etat (cle TEXT PRIMARY KEY, valeur TEXT);
"""


class DB:
    """Petite couche commune : on écrit le SQL avec %s, converti en ? pour SQLite."""

    def __init__(self):
        url = os.environ.get("DATABASE_URL")
        if url:
            import psycopg
            from psycopg.rows import dict_row
            self.con = psycopg.connect(url, row_factory=dict_row)
            self.pg = True
        else:
            self.con = sqlite3.connect(DB_PATH)
            self.con.row_factory = sqlite3.Row
            self.pg = False
        for stmt in filter(str.strip, SCHEMA.split(";")):
            self.con.execute(stmt)
        self.con.commit()

    def execute(self, sql, params=()):
        if not self.pg:
            sql = sql.replace("%s", "?")
        return self.con.execute(sql, params)

    def commit(self):
        self.con.commit()

    def close(self):
        self.con.close()

    def etat(self, cle):
        row = self.execute("SELECT valeur FROM suivi_etat WHERE cle=%s", (cle,)).fetchone()
        return row["valeur"] if row else None

    def set_etat(self, cle, valeur):
        self.execute("INSERT INTO suivi_etat(cle, valeur) VALUES (%s,%s)"
                     " ON CONFLICT(cle) DO UPDATE SET valeur=excluded.valeur", (cle, valeur))
        self.commit()


def db():
    return DB()


# ---------------------------------------------------------------- Telegram

def notifier(texte):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(texte)  # pas de Telegram configuré : on affiche juste
        return
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat, "text": texte, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=30,
    )
    if r.status_code >= 400:
        print(f"Telegram a refusé le message ({r.status_code}): {r.text[:300]}", file=sys.stderr)


def euros(montant, devise="EUR"):
    signe = "+" if montant > 0 else ("−" if montant < 0 else "")
    s = f"{abs(montant):,.2f}".replace(",", " ").replace(".", ",")
    return f"{signe}{s} {'€' if devise == 'EUR' else devise}"


def motifs_internes():
    """Mots-clés (variable SUIVI_VIREMENTS_INTERNES, séparés par des virgules) qui signalent
    un virement entre tes propres comptes : ton nom, « Top-up », « Rechargement »…"""
    brut = os.environ.get("SUIVI_VIREMENTS_INTERNES", "")
    return [m.strip().lower() for m in brut.split(",") if m.strip()]


def est_interne(contrepartie, libelle, motifs=None):
    motifs = motifs_internes() if motifs is None else motifs
    texte = f"{contrepartie or ''} {libelle or ''}".lower()
    return any(m in texte for m in motifs)


# ---------------------------------------------------------------- normalisation d'une opération

def normaliser(compte_uid, tx):
    amt = tx.get("transaction_amount") or {}
    montant = Decimal(str(amt.get("amount", "0")))
    if tx.get("credit_debit_indicator") == "DBIT" and montant > 0:
        montant = -montant
    date = tx.get("booking_date") or tx.get("value_date") or tx.get("transaction_date") or dt.date.today().isoformat()
    remise = tx.get("remittance_information") or []
    libelle = " ".join(remise) if isinstance(remise, list) else str(remise)
    if montant < 0:
        contrepartie = (tx.get("creditor") or {}).get("name")
    else:
        contrepartie = (tx.get("debtor") or {}).get("name")
    ref = tx.get("entry_reference") or tx.get("transaction_id")
    if ref:
        cle = f"{compte_uid}:{ref}"
    else:
        empreinte = json.dumps([date, str(montant), libelle, contrepartie], ensure_ascii=False)
        cle = f"{compte_uid}:h:" + hashlib.sha256(empreinte.encode()).hexdigest()[:24]
    return {
        "cle": cle,
        "date": date,
        "montant": montant,
        "devise": amt.get("currency", "EUR"),
        "libelle": (libelle or "").strip(),
        "contrepartie": contrepartie,
        "statut": tx.get("status", "BOOK"),
    }


# ---------------------------------------------------------------- commandes

def cmd_banques(args):
    eb = EnableBanking()
    for a in eb.get("/aspsps", {"country": args.pays})["aspsps"]:
        if not args.filtre or args.filtre.lower() in a["name"].lower():
            print(f'{a["name"]}  ({a["country"]})')


def cmd_lier(args):
    eb = EnableBanking()
    redirect = env("EB_REDIRECT_URL")
    # La durée max dépend de la banque (souvent 180 jours) : on demande 180 et la banque plafonne si besoin.
    valid_until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=args.jours)).isoformat()
    state = str(uuid.uuid4())
    auth = eb.post("/auth", {
        "access": {"valid_until": valid_until},
        "aspsp": {"name": args.banque, "country": args.pays},
        "state": state,
        "redirect_url": redirect,
        "psu_type": "personal",
    })
    print("\n1) Ouvre ce lien et connecte-toi à ta banque :\n")
    print("   " + auth["url"] + "\n")
    print("2) Après validation, ta banque te renvoie vers ton URL de redirection.")
    print("   Copie l'adresse COMPLÈTE de cette page (elle contient ?code=...) et colle-la ici.\n")
    retour = input("URL de retour : ").strip()
    q = parse_qs(urlparse(retour).query)
    code = (q.get("code") or [retour])[0]
    session = eb.post("/sessions", {"code": code})
    validite = (session.get("access") or {}).get("valid_until", valid_until)
    con = db()
    for acc in session.get("accounts", []):
        uid = acc["uid"] if isinstance(acc, dict) else acc
        iban = ((acc.get("account_id") or {}).get("iban") if isinstance(acc, dict) else None)
        nom = (acc.get("name") or acc.get("product")) if isinstance(acc, dict) else None
        con.execute(
            "INSERT INTO suivi_comptes(uid, banque, libelle, iban, session_id, valide_jusqu_au) VALUES (%s,%s,%s,%s,%s,%s)"
            " ON CONFLICT(uid) DO UPDATE SET banque=excluded.banque, libelle=excluded.libelle, iban=excluded.iban,"
            " session_id=excluded.session_id, valide_jusqu_au=excluded.valide_jusqu_au",
            (uid, args.banque, nom, iban, session.get("session_id"), validite),
        )
        print(f"✓ Compte relié : {args.banque} {nom or ''} {iban or uid}")
    con.commit()
    con.close()
    print("\nLance maintenant : python suivi.py synchro   (la 1re synchro importe 30 jours sans notifier)")


def cmd_synchro(args, con=None):
    eb = EnableBanking()
    con = con or db()
    comptes = con.execute("SELECT * FROM suivi_comptes").fetchall()
    if not comptes:
        sys.exit("Aucun compte relié. Lance d'abord : python suivi.py lier \"BNP Paribas\" FR")
    maintenant = dt.datetime.now(dt.timezone.utc)
    total_nouvelles, comptes_suivis = 0, 0  # pour le message « zéro nouvelle opération »
    for c in comptes:
        historique = getattr(args, "jours", None)
        premiere = c["derniere_synchro"] is None or bool(historique)  # import d'historique : silencieux
        depuis = dt.date.today() - dt.timedelta(days=historique or (30 if premiere else 5))
        try:
            txs = eb.transactions(c["uid"], depuis)
        except RuntimeError as e:
            print(f"[{c['banque']}] erreur : {e}", file=sys.stderr)
            if "EXPIRED" in str(e).upper() or "401" in str(e) or "403" in str(e):
                notifier(f"⚠️ L'accès à <b>{c['banque']}</b> semble expiré. Relance : python suivi.py lier \"{c['banque']}\" FR")
            continue
        nouvelles = []
        for tx in txs:
            op = normaliser(c["uid"], tx)
            if op["statut"] != "BOOK":
                continue  # on ignore les opérations en attente pour éviter les doublons
            cur = con.execute(
                "INSERT INTO suivi_operations(cle, compte_uid, date, montant, devise, libelle, contrepartie, brut, vu_le)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(cle) DO NOTHING",
                (op["cle"], c["uid"], op["date"], str(op["montant"]), op["devise"], op["libelle"],
                 op["contrepartie"], json.dumps(tx, ensure_ascii=False), maintenant.isoformat()),
            )
            if cur.rowcount:
                nouvelles.append(op)
        con.execute("UPDATE suivi_comptes SET derniere_synchro=%s WHERE uid=%s", (maintenant.isoformat(), c["uid"]))
        con.commit()
        if premiere:
            print(f"[{c['banque']}] import initial : {len(nouvelles)} opérations (pas de notification)")
            continue
        for op in sorted(nouvelles, key=lambda o: o["date"]):
            qui = op["contrepartie"] or op["libelle"] or "(sans libellé)"
            if est_interne(op["contrepartie"], op["libelle"]):
                notifier(f"🔁 <b>{euros(op['montant'], op['devise'])}</b> · {c['banque']}\n{qui}\n"
                         f"<i>{op['date']} · virement interne, ignoré dans les bilans</i>")
                continue
            emoji = "🟢" if op["montant"] > 0 else "🔴"
            notifier(f"{emoji} <b>{euros(op['montant'], op['devise'])}</b> · {c['banque']}\n{qui}\n<i>{op['date']}</i>")
        print(f"[{c['banque']}] {len(nouvelles)} nouvelle(s) opération(s)")
        total_nouvelles += len(nouvelles)
        comptes_suivis += 1
        # Rappel avant expiration du consentement (souvent 180 jours en Europe)
        if c["valide_jusqu_au"]:
            try:
                fin = dt.datetime.fromisoformat(c["valide_jusqu_au"].replace("Z", "+00:00"))
                jours = (fin - maintenant).days
                if 0 <= jours <= 7 and maintenant.hour < 6:
                    notifier(f"⏳ L'accès à <b>{c['banque']}</b> expire dans {jours} jour(s). Pense à relancer « lier ».")
            except ValueError:
                pass
    # Un passage sans rien de neuf le dit quand même (désactivable : SUIVI_NOTIF_ZERO=0)
    if comptes_suivis and total_nouvelles == 0 and os.environ.get("SUIVI_NOTIF_ZERO", "1") != "0":
        heure = dt.datetime.now(TZ).strftime("%H:%M")
        notifier(f"✓ Synchro de {heure} : zéro nouvelle opération")


def bornes_semaine(en_cours=False, aujourd_hui=None):
    j = aujourd_hui or dt.datetime.now(TZ).date()
    lundi = j - dt.timedelta(days=j.weekday())
    if not en_cours:
        lundi -= dt.timedelta(days=7)
    return lundi, lundi + dt.timedelta(days=6)


def bornes_mois(precedent=False, aujourd_hui=None):
    j = aujourd_hui or dt.datetime.now(TZ).date()
    debut = j.replace(day=1)
    if precedent:
        debut = (debut - dt.timedelta(days=1)).replace(day=1)
    suivant = (debut + dt.timedelta(days=32)).replace(day=1)
    return debut, suivant - dt.timedelta(days=1)


MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]


def calcul_bilan(con, debut, fin):
    rows = con.execute(
        "SELECT o.montant, o.devise, o.libelle, o.contrepartie, c.banque FROM suivi_operations o"
        " JOIN suivi_comptes c ON c.uid = o.compte_uid WHERE o.date BETWEEN %s AND %s",
        (debut.isoformat(), fin.isoformat()),
    ).fetchall()
    motifs = motifs_internes()
    internes = [r for r in rows if est_interne(r["contrepartie"], r["libelle"], motifs)]
    rows = [r for r in rows if not est_interne(r["contrepartie"], r["libelle"], motifs)]
    entrees = sum((Decimal(r["montant"]) for r in rows if Decimal(r["montant"]) > 0), Decimal(0))
    sorties = sum((Decimal(r["montant"]) for r in rows if Decimal(r["montant"]) < 0), Decimal(0))
    par_banque = {}
    for r in rows:
        par_banque[r["banque"]] = par_banque.get(r["banque"], Decimal(0)) + Decimal(r["montant"])
    depenses = {}
    for r in rows:
        m = Decimal(r["montant"])
        if m < 0:
            qui = (r["contrepartie"] or r["libelle"] or "?")[:40]
            depenses[qui] = depenses.get(qui, Decimal(0)) + m
    top = sorted(depenses.items(), key=lambda kv: kv[1])[:5]
    return {"n": len(rows), "internes": len(internes), "entrees": entrees, "sorties": sorties, "solde": entrees + sorties,
            "par_banque": par_banque, "top": top}


def texte_bilan(b, debut, fin, mensuel=False, mi_mois=False):
    periode = "Mois" if mensuel else ("Quinzaine" if mi_mois else "Semaine")
    signe = f"✅ {periode} en POSITIF" if b["solde"] >= 0 else f"❌ {periode} en NÉGATIF"
    if mensuel:
        titre = f"📅 <b>Bilan de {MOIS[debut.month - 1]} {debut.year}</b>"
    elif mi_mois:
        titre = f"⚖️ <b>Bilan de mi-mois : du {debut:%d/%m} au {fin:%d/%m}</b>"
    else:
        titre = f"📊 <b>Bilan du {debut:%d/%m} au {fin:%d/%m}</b>"
    lignes = [
        titre,
        "",
        f"Entrées : <b>{euros(b['entrees'])}</b>",
        f"Sorties : <b>{euros(b['sorties'])}</b>",
        f"Solde net : <b>{euros(b['solde'])}</b>",
        signe,
        "",
        f"{b['n']} opération(s)" + (f" · {b['internes']} virement(s) interne(s) exclu(s)" if b.get("internes") else ""),
    ]
    for banque, m in sorted(b["par_banque"].items()):
        lignes.append(f"• {banque} : {euros(m)}")
    if mi_mois:
        jours_ecoules = (fin - debut).days + 1
        jours_mois = (bornes_mois(aujourd_hui=debut)[1] - debut).days + 1
        projection = b["sorties"] / jours_ecoules * jours_mois
        lignes.append(f"📈 À ce rythme, sorties fin de mois : <b>{euros(projection.quantize(Decimal('0.01')))}</b>")
    if b["top"]:
        lignes += ["", "Plus grosses dépenses :"]
        lignes += [f"• {qui} : {euros(m)}" for qui, m in b["top"]]
    return "\n".join(lignes)


def cmd_bilan(args, con=None):
    con = con or db()
    mensuel = getattr(args, "mois", False) or getattr(args, "mois_precedent", False)
    mi_mois = getattr(args, "mi_mois", False)
    if mi_mois:
        debut = dt.datetime.now(TZ).date().replace(day=1)
        fin = debut.replace(day=13)
    elif mensuel:
        debut, fin = bornes_mois(getattr(args, "mois_precedent", False))
    else:
        debut, fin = bornes_semaine(getattr(args, "semaine_en_cours", False))
    notifier(texte_bilan(calcul_bilan(con, debut, fin), debut, fin, mensuel, mi_mois))
    return debut


def cmd_auto(args):
    """Lancé par le cron Railway : synchro, puis le bilan une seule fois le lundi à partir de 7 h (heure de Paris)."""
    con = db()
    try:
        cmd_synchro(args, con)
        maintenant = dt.datetime.now(TZ)
        lundi = (maintenant.date() - dt.timedelta(days=maintenant.weekday())).isoformat()
        if maintenant.weekday() == 0 and maintenant.hour >= 7 and con.etat("dernier_bilan") != lundi:
            cmd_bilan(args, con)
            con.set_etat("dernier_bilan", lundi)
            print("Bilan hebdo envoyé")
        mois = maintenant.date().replace(day=1).isoformat()
        if maintenant.day == 1 and maintenant.hour >= 7 and con.etat("dernier_bilan_mois") != mois:
            cmd_bilan(argparse.Namespace(mois=False, mois_precedent=True), con)
            con.set_etat("dernier_bilan_mois", mois)
            print("Bilan mensuel envoyé")
        if maintenant.day == 14 and maintenant.hour >= 7 and con.etat("dernier_bilan_mi_mois") != mois:
            cmd_bilan(argparse.Namespace(mi_mois=True), con)
            con.set_etat("dernier_bilan_mi_mois", mois)
            print("Bilan de mi-mois envoyé")
    finally:
        con.close()


def main():
    p = argparse.ArgumentParser(description="Suivi des dépenses BNP Paribas + Revolut")
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("banques"); s.add_argument("pays", nargs="?", default="FR"); s.add_argument("--filtre")
    s.set_defaults(f=cmd_banques)
    s = sp.add_parser("lier"); s.add_argument("banque"); s.add_argument("pays", nargs="?", default="FR")
    s.add_argument("--jours", type=int, default=180); s.set_defaults(f=cmd_lier)
    s = sp.add_parser("synchro"); s.add_argument("--jours", type=int,
        help="importe N jours d'historique sans notifier (ex. --jours 130)")
    s.set_defaults(f=cmd_synchro)
    s = sp.add_parser("bilan"); s.add_argument("--semaine-en-cours", action="store_true")
    s.add_argument("--mois", action="store_true", help="bilan du mois en cours")
    s.add_argument("--mois-precedent", action="store_true", help="bilan du mois dernier complet")
    s.add_argument("--mi-mois", action="store_true", help="bilan du 1er au 13 du mois en cours")
    s.set_defaults(f=cmd_bilan)
    s = sp.add_parser("auto"); s.set_defaults(f=cmd_auto)
    args = p.parse_args()
    args.f(args)


if __name__ == "__main__":
    main()
