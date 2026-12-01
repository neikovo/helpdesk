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


def cmd_serve(args, cfg):
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = create_app(cfg)
    uvicorn.run(app, host=args.host or cfg["server"]["host"], port=args.port or int(cfg["server"]["port"]),
                log_level="info", proxy_headers=True)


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
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    {"init": cmd_init, "create-user": cmd_create_user, "serve": cmd_serve, "demo": cmd_demo}[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
