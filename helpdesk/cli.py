"""Command line: helpdesk init | create-user | serve | demo."""
from __future__ import annotations

import argparse
import getpass
import logging
import random
import sys
from datetime import timedelta

from .app import Services, create_app
from .config import load_config
from .db import iso, now


def cmd_init(args, cfg):
    s = Services(cfg)
    print(f"База данни: {cfg.db_path}")
    if s.db.one("SELECT 1 FROM users WHERE role='admin'"):
        print("Вече има администратор.")
        return
    email = args.email or input("Имейл на администратора: ").strip()
    name = args.name or input("Име: ").strip() or "Администратор"
    pw = args.password or getpass.getpass("Парола: ")
    s.auth.create_user(name=name, email=email, role="admin", password=pw, source="local")
    print(f"Създаден администратор {email}.")


def cmd_create_user(args, cfg):
    s = Services(cfg)
    uid = s.auth.create_user(name=args.name, email=args.email, username=args.username, role=args.role,
                             password=args.password, department=args.department or "")
    print(f"Създаден потребител #{uid}")


def uvicorn_config(cfg, host=None, port=None, log_config="default"):
    """Shared by `serve` and the Windows service. HTTPS when [server] ssl_certfile/ssl_keyfile are set."""
    import uvicorn
    srv = cfg["server"]
    kw = {}
    if srv.get("ssl_certfile") and srv.get("ssl_keyfile"):
        kw = {"ssl_certfile": str(cfg.resolve(srv["ssl_certfile"])), "ssl_keyfile": str(cfg.resolve(srv["ssl_keyfile"]))}
    extra = {} if log_config == "default" else {"log_config": log_config}
    return uvicorn.Config(create_app(cfg), host=host or srv["host"], port=port or int(srv["port"]),
                          log_level="info", proxy_headers=True, **kw, **extra)


def cmd_serve(args, cfg):
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = uvicorn_config(cfg, args.host, args.port)
    scheme = "https" if config.ssl_certfile else "http"
    print(f"ИТ Helpdesk: {scheme}://{config.host}:{config.port}")
    uvicorn.Server(config).run()


def cmd_import_pfx(args, cfg):
    """Certificate from your CA exported as .pfx/.p12 -> data/tls/helpdesk.crt + helpdesk.key (PEM)."""
    from pathlib import Path

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    data = Path(args.pfx).read_bytes()
    key, cert, extra = pkcs12.load_key_and_certificates(data, args.password.encode() if args.password else None)
    if key is None or cert is None:
        raise SystemExit("В PFX файла няма ключ или сертификат.")
    out = cfg.data_dir / "tls"
    out.mkdir(parents=True, exist_ok=True)
    chain = cert.public_bytes(serialization.Encoding.PEM) + b"".join(
        c.public_bytes(serialization.Encoding.PEM) for c in (extra or []))
    (out / "helpdesk.crt").write_bytes(chain)
    (out / "helpdesk.key").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                         serialization.PrivateFormat.TraditionalOpenSSL,
                                                         serialization.NoEncryption()))
    print(f"Сертификатът е импортиран: {out / 'helpdesk.crt'} (валиден до {cert.not_valid_after_utc:%d.%m.%Y})")


def cmd_make_cert(args, cfg):
    """Self-signed certificate for HTTPS inside the company network (browsers will ask to trust it once,
    or distribute it via GPO). For production prefer a certificate from your internal CA."""
    import datetime as _dt
    import ipaddress
    import socket

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    host = args.host or socket.getfqdn()
    names = [x509.DNSName(host)]
    if "." in host:
        names.append(x509.DNSName(host.split(".")[0]))
    names.append(x509.DNSName("localhost"))
    for ip in (args.ip or []) + ["127.0.0.1"]:
        names.append(x509.IPAddress(ipaddress.ip_address(ip)))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "IT Helpdesk")])
    start = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=5)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(start)
            .not_valid_after(start + _dt.timedelta(days=int(args.days)))
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256()))
    out = cfg.data_dir / "tls"
    out.mkdir(parents=True, exist_ok=True)
    (out / "helpdesk.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (out / "helpdesk.key").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                         serialization.PrivateFormat.TraditionalOpenSSL,
                                                         serialization.NoEncryption()))
    print(f"Сертификат за {host}: {out / 'helpdesk.crt'} (валиден {args.days} дни)")
    print("Добавете в config.toml, секция [server]:")
    print('  ssl_certfile = "data/tls/helpdesk.crt"')
    print('  ssl_keyfile = "data/tls/helpdesk.key"')
    print(f'  base_url = "https://{host}:{cfg["server"]["port"]}"')


DEMO_USERS = [
    ("Иван Петров", "ivan.petrov@demo.local", "ipetrov", "Счетоводство", "1201"),
    ("Мария Георгиева", "maria.georgieva@demo.local", "mgeorgieva", "ЧР", "1305"),
    ("Георги Димитров", "georgi.dimitrov@demo.local", "gdimitrov", "Поддръжка", "2210"),
    ("Елена Стоянова", "elena.stoyanova@demo.local", "estoyanova", "Търговски", "1410"),
    ("Николай Василев", "nikolay.vasilev@demo.local", "nvasilev", "Производство", "3105"),
    ("Десислава Колева", "desislava.koleva@demo.local", "dkoleva", "Логистика", "1520"),
]
DEMO_TICKETS = [
    ("Не печата принтерът на 2-ри етаж", "Принтер", "P3", "Изписва 'Offline', рестартирах го - без промяна."),
    ("Outlook не синхронизира пощата", "Имейл / Outlook", "P2", "От сутринта не получавам нови писма."),
    ("Нямам достъп до споделената папка Счетоводство", "Достъп / пароли", "P3", "Пише 'Access denied'."),
    ("Блокирала ми е паролата", "Достъп / пароли", "P2", "Три пъти грешна парола, акаунтът е заключен."),
    ("Бавен компютър", "Хардуер", "P4", "Компютърът се бави много при отваряне на Excel."),
    ("Няма интернет в залата на 3-ти етаж", "Мрежа / интернет", "P1", "Цялата зала е без мрежа, имаме среща в 14:00."),
    ("Инсталиране на AutoCAD", "Софтуер", "P4", "Нужен ми е AutoCAD LT за новия проект."),
    ("Телефонът ми няма сигнал за линия", "Телефония", "P3", "Вътрешен 1410 - няма сигнал."),
    ("Мониторът мига", "Хардуер", "P3", "Мониторът мига от време на време."),
    ("Грешка при влизане в ERP", "Софтуер", "P2", "Грешка 'Session expired' веднага след вход."),
    ("Нов служител - нужен акаунт и компютър", "Друго", "P3", "Започва на 1-ви, отдел Логистика."),
    ("VPN не се свързва от вкъщи", "Мрежа / интернет", "P3", "FortiClient дава грешка -14."),
]


def cmd_demo(args, cfg):
    """Fill the database with demo people and tickets spread over the last weeks."""
    s = Services(cfg)
    if not s.db.one("SELECT 1 FROM users WHERE role='admin'"):
        s.auth.create_user(name="Администратор", email="admin@demo.local", role="admin", password="admin",
                           source="local")
        print("Администратор: admin@demo.local / admin")
    agents = []
    for name, email in [("Петър ИТ", "petar.it@demo.local"), ("Стефан ИТ", "stefan.it@demo.local")]:
        u = s.auth.find_by_email(email)
        agents.append(u["id"] if u else s.auth.create_user(name=name, email=email, role="agent", password="demo"))
    reqs = []
    for name, email, username, dept, phone in DEMO_USERS:
        u = s.auth.find_by_email(email)
        reqs.append(u["id"] if u else s.auth.create_user(name=name, email=email, username=username,
                                                         department=dept, phone=phone, password="demo"))
    rnd = random.Random(7)
    sources = ["web", "web", "email", "phone", "agent"]
    for i in range(args.count):
        subj, cat, pr, desc = DEMO_TICKETS[i % len(DEMO_TICKETS)]
        t = s.tickets.create(requester_id=rnd.choice(reqs), subject=subj, description=desc, category=cat,
                             priority=pr, source=rnd.choice(sources))
        age = timedelta(hours=rnd.uniform(0.2, 24 * 28))
        created = now() - age
        sla = cfg["sla"][pr]
        s.db.run("UPDATE tickets SET created_at=?, updated_at=?, response_due=?, resolve_due=? WHERE id=?",
                 (iso(created), iso(created), iso(created + timedelta(hours=float(sla["response_hours"]))),
                  iso(created + timedelta(hours=float(sla["resolve_hours"]))), t["id"]))
        s.db.run("UPDATE events SET created_at=? WHERE ticket_id=?", (iso(created), t["id"]))
        roll = rnd.random()
        if roll < 0.15:
            continue  # stays new / unassigned
        agent_id = rnd.choice(agents)
        s.db.run("UPDATE tickets SET assignee_id=?, status='open' WHERE id=?", (agent_id, t["id"]))
        resp = created + timedelta(hours=rnd.uniform(0.1, float(sla["response_hours"]) * 1.4))
        if resp < now():
            s.db.run("UPDATE tickets SET first_response_at=?, status='in_progress' WHERE id=?", (iso(resp), t["id"]))
            s.db.run("INSERT INTO comments (ticket_id, author_id, body, created_at) VALUES (?,?,?,?)",
                     (t["id"], agent_id, "Здравейте, поемам заявката и ще се свържа с вас.", iso(resp)))
        if roll > 0.45:
            done = created + timedelta(hours=rnd.uniform(0.5, float(sla["resolve_hours"]) * 1.3))
            if done < now():
                status = "closed" if done < now() - timedelta(days=3) else "resolved"
                s.db.run("UPDATE tickets SET status=?, resolved_at=?, closed_at=? WHERE id=?",
                         (status, iso(done), iso(done) if status == "closed" else None, t["id"]))
        # Flag late answers / resolutions on finished tickets (check_sla only looks at active ones).
        s.db.run("UPDATE tickets SET response_breached=1 WHERE id=? AND first_response_at > response_due", (t["id"],))
        s.db.run("UPDATE tickets SET resolve_breached=1 WHERE id=? AND resolved_at > resolve_due", (t["id"],))
    s.db.run("UPDATE outbox SET status='stored' WHERE status='pending'")
    n = s.tickets.check_sla()
    print(f"Създадени {args.count} демо заявки ({n} SLA просрочия). ИТ: petar.it@demo.local / demo")


def main(argv=None):
    p = argparse.ArgumentParser(prog="helpdesk", description="ИТ Helpdesk")
    p.add_argument("-c", "--config", default=None, help="път до config.toml")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("init", help="създава базата и първия администратор")
    a.add_argument("--email"); a.add_argument("--name"); a.add_argument("--password")
    a = sub.add_parser("create-user", help="добавя потребител")
    a.add_argument("--name", required=True); a.add_argument("--email"); a.add_argument("--username")
    a.add_argument("--role", choices=["requester", "agent", "admin"], default="requester")
    a.add_argument("--password"); a.add_argument("--department")
    a = sub.add_parser("serve", help="стартира уеб сървъра")
    a.add_argument("--host"); a.add_argument("--port", type=int)
    a = sub.add_parser("demo", help="пълни базата с демо данни")
    a.add_argument("--count", type=int, default=40)
    a = sub.add_parser("make-cert", help="създава самоподписан сертификат за HTTPS в data/tls/")
    a.add_argument("--host", help="име на сървъра (по подразбиране: името на този компютър)")
    a.add_argument("--ip", action="append", help="IP адрес на сървъра (може няколко)")
    a.add_argument("--days", default=825)
    a = sub.add_parser("import-pfx", help="внася сертификат от вашия CA (.pfx) в data/tls/")
    a.add_argument("pfx")
    a.add_argument("--password", default="")
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    {"init": cmd_init, "create-user": cmd_create_user, "serve": cmd_serve, "demo": cmd_demo,
     "make-cert": cmd_make_cert, "import-pfx": cmd_import_pfx}[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
