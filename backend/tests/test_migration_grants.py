"""Final review M2 (Release 3.3): every migration from 013 on that creates a table also grants it to uacc_app
explicitly, so a database restored without the isolation's default privileges still works."""
import re

from uacc.config import ROOT

MIGRATIONS = ROOT / "backend" / "uacc" / "migrations"


def test_every_new_table_is_granted_to_the_app_role():
    for path in sorted(MIGRATIONS.glob("*.sql")):
        if int(path.name[:3]) < 13:
            continue
        sql = path.read_text()
        created = re.findall(r"^create table (?:if not exists )?(\w+)", sql, re.M | re.I)
        granted = {t.strip() for g in re.findall(r"grant [^;]*? on ([\w,\s]+?)\s+to uacc_app", sql, re.I)
                   for t in g.split(",")}
        missing = [t for t in created if t not in granted]
        assert not missing, f"{path.name}: no uacc_app grant for {missing}"
