#!/usr/bin/env python3
"""
Initialize database for fresh BNK-Forge v2 installations.

This script:
1. Creates all tables from models.py using SQLAlchemy
2. Stamps the database with the latest Alembic migration version
3. Seeds initial data (application settings, templates, etc.)

Use this for fresh installations only. Existing databases should use alembic upgrade.
"""
import sys

from alembic.config import Config
from sqlalchemy import create_engine, inspect

from alembic import command
from database import DATABASE_URL
from models import Base


def init_database():
    """Initialize database with base schema and mark as migrated."""
    print("🔧 Initializing BNK-Forge v2 database...")

    # Create engine
    engine = create_engine(DATABASE_URL)

    # Check if database is already initialized
    inspector = inspect(engine)
    existing_tables = inspector.get_table_names()

    # entrypoint.sh only calls init_db.py when there is NO alembic_version table
    # (a "fresh database"). create_all builds the full ORM schema; stamp head
    # records it as current without replaying the incremental ALTER migrations
    # (which assume a pre-existing v1 schema and cannot run from empty — see #161
    # and the migration-roundtrip CI job notes). We DELIBERATELY keep stamp-to-head
    # here rather than running `alembic upgrade head`: the chain's base revision is
    # an ALTER TABLE that presupposes existing tables, so replaying it against a
    # create_all schema would error ("column already exists"). The masking risk the
    # issue raises is instead closed by the post-init drift guard below, which fails
    # loud if the stamped schema is actually missing anything the ORM expects.
    alembic_cfg = Config("alembic.ini")

    if existing_tables:
        print(f"⚠️  Database already has {len(existing_tables)} tables")
        print("   Existing tables:", ", ".join(existing_tables[:5]))
        if len(existing_tables) > 5:
            print(f"   ... and {len(existing_tables) - 5} more")
        print("\n   Skipping table creation (already initialized)")
    else:
        # Create all tables from models
        print("\n📊 Creating tables from models...")
        Base.metadata.create_all(bind=engine)
        print("✅ Tables created")

    # Stamp database with latest migration version
    print("\n📝 Stamping database with latest migration...")
    command.stamp(alembic_cfg, "head")
    print("✅ Database stamped with latest migration version")

    # Drift guard (#161): stamping head records "at head" without verifying the
    # schema actually matches the ORM — that masking is the root cause from the
    # issue. Verify ORM metadata matches the live DB before declaring success,
    # so a stamped-but-divergent schema fails here instead of crashing at runtime.
    from startup_steps import _detect_missing_schema

    with engine.connect() as conn:
        missing = _detect_missing_schema(conn)
    if missing:
        print("\n❌ Schema drift after init — the DB is MISSING objects the ORM expects:")
        for item in missing:
            print(f"   - {item}")
        raise RuntimeError(
            "init_db produced a schema the ORM does not match — refusing to declare success"
        )
    print("✅ Schema drift check passed (ORM matches DB)")

    # Seed rows that live inside migration `upgrade()` functions. Because
    # `create_all()` + `stamp(head)` skips the migration bodies entirely,
    # those seeds never run on a fresh install. Do them explicitly here
    # (idempotent — each checks uniqueness before inserting).
    print("\n🌱 Seeding initial data...")
    seed_initial_data(engine)
    print("✅ Initial data seeded")

    print("\n✅ Database initialization complete!")
    return True


CLOUDDOCS_BNK_RELEASE_SEEDS: tuple[dict[str, object], ...] = (
    {
        "ga_label": "BNK 2.4.3 GA",
        "product_line": "BNK",
        "manifest_version": "2.4.3-3.3175.0-0.0.671",
        "flo_version_prefix": "2.30.0-0.11.8",
        "flo_version_min": "2.30.0-0.11.8",
        "flo_version_max": "3.0.0",
        "min_k8s": "1.32",
        "max_k8s": "1.35",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/bigip-next-for-kubernetes/latest/",
        "notes": "CloudDocs BNK 2.4.3 GA release notes + verified manifest 2.4.3-3.3175.0-0.0.671 and FLO v2.30.0-0.11.8.",
    },
    {
        "ga_label": "BNK 2.4.1 GA",
        "product_line": "BNK",
        "manifest_version": "2.4.1-3.3175.0-0.0.527",
        "flo_version_prefix": "2.30",
        "flo_version_min": "2.30.0",
        "flo_version_max": "3.0.0",
        "min_k8s": "1.32",
        "max_k8s": "1.35",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/bigip-next-for-kubernetes/latest/",
        "notes": "CloudDocs BNK 2.4.1 GA release notes + FLO 2.30.x track range.",
    },
    {
        "ga_label": "BNK 2.3 GA",
        "product_line": "BNK",
        "manifest_version": "2.3.0",
        "flo_version_prefix": "2.21",
        "flo_version_min": "2.21.0",
        "flo_version_max": "2.22.0",
        "min_k8s": "1.30",
        "max_k8s": "1.31",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/bigip-next-for-kubernetes/latest/",
        "notes": "CloudDocs BNK 2.3 GA release notes + FLO 2.21.x track range.",
    },
    {
        "ga_label": "BNK 2.2 GA",
        "product_line": "BNK",
        "manifest_version": "2.2",
        "flo_version_prefix": "2.9",
        "flo_version_min": "2.0.0",
        "flo_version_max": "2.20.0",
        "min_k8s": "1.30",
        "max_k8s": "1.30",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/cloud/bigip-next-for-k8s/2.2/",
        "notes": "CloudDocs BNK 2.2 GA release notes + FLO 2.9.x track range.",
    },
    {
        "ga_label": "BNK 2.1.1",
        "product_line": "BNK",
        "manifest_version": "2.1.1",
        "flo_version_prefix": "1.198",
        "flo_version_min": "1.198.0",
        "flo_version_max": "1.199.0",
        "min_k8s": "1.26",
        "max_k8s": "1.29",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/cloud/bigip-next-for-k8s/2.1/",
        "notes": "CloudDocs BNK 2.1.1 release notes (FLO v1.198.x).",
    },
    {
        "ga_label": "BNK 2.1.0",
        "product_line": "BNK",
        "manifest_version": "2.1.0",
        "flo_version_prefix": "1.198",
        "flo_version_min": "1.198.0",
        "flo_version_max": "1.199.0",
        "min_k8s": "1.26",
        "max_k8s": "1.29",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/cloud/bigip-next-for-k8s/2.1/",
        "notes": "CloudDocs BNK 2.1 GA release notes (FLO v1.198.x).",
    },
    {
        "ga_label": "BNK 2.0",
        "product_line": "BNK",
        "manifest_version": "2.0.0",
        "flo_version_prefix": "1.197",
        "flo_version_min": "1.0.0",
        "flo_version_max": "1.198.0",
        "min_k8s": "1.25",
        "max_k8s": "1.28",
        "source_type": "clouddocs",
        "source_url": "https://clouddocs.f5.com/cloud/bigip-next-for-k8s/2.0/",
        "notes": "CloudDocs BNK 2.0 release notes (FLO v1.197.x).",
    },
)

DOCA_IMAGE_SEEDS: tuple[dict[str, object], ...] = (
    {
        "version": "2.9.2",
        "package_name": "doca-all",
        "description": "DOCA 2.9.2 — mst-tools, rshim, mlnx-sf, OVS, firmware (BNK 2.2 tested)",
        "is_default": True,
        "target": "both",
    },
    {
        "version": "2.8.0",
        "package_name": "doca-all",
        "description": "DOCA 2.8.0 — previous stable release",
        "is_default": False,
        "target": "both",
    },
)


def seed_catalog_release_baselines(conn) -> dict[str, int]:
    """Idempotently seed clouddocs BNK release ranges & DOCA software images.

    Shared between ``init_db.py`` (fresh empty-DB bootstrap where Alembic
    migrations are stamped rather than replayed) and ``startup_steps.py``
    (self-healing installs that previously initialized via ``init_db.py``).
    """
    from datetime import UTC, datetime

    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    tables = set(sa_inspect(conn).get_table_names())
    bnk_seeded = 0
    doca_seeded = 0
    now = datetime.now(UTC)

    if "bnk_releases" in tables:
        for row in CLOUDDOCS_BNK_RELEASE_SEEDS:
            existing = conn.execute(
                text(
                    "SELECT id, flo_version_prefix, flo_version_max "
                    "FROM bnk_releases WHERE ga_label = :ga_label AND product_line = :product_line"
                ),
                {"ga_label": row["ga_label"], "product_line": row["product_line"]},
            ).first()
            if existing is None:
                conn.execute(
                    text(
                        "INSERT INTO bnk_releases "
                        "(ga_label, product_line, manifest_version, flo_version_prefix, "
                        " flo_version_min, flo_version_max, min_k8s, max_k8s, "
                        " source_type, source_url, notes, is_active, created_at, updated_at) "
                        "VALUES (:ga_label, :product_line, :manifest_version, :flo_version_prefix, "
                        " :flo_version_min, :flo_version_max, :min_k8s, :max_k8s, "
                        " :source_type, :source_url, :notes, :is_active, :now, :now)"
                    ),
                    {**row, "is_active": True, "now": now},
                )
                bnk_seeded += 1
            elif row["ga_label"] == "BNK 2.4.1 GA" and existing[2] is None:
                # Heal fresh-DB OCI-only row missing FLO 2.30.x range bounds
                conn.execute(
                    text(
                        "UPDATE bnk_releases SET flo_version_prefix = :pfx, "
                        "flo_version_min = :fmin, flo_version_max = :fmax, updated_at = :now "
                        "WHERE id = :id"
                    ),
                    {
                        "id": existing[0],
                        "pfx": row["flo_version_prefix"],
                        "fmin": row["flo_version_min"],
                        "fmax": row["flo_version_max"],
                        "now": now,
                    },
                )
                bnk_seeded += 1

    if "doca_software_images" in tables:
        for drow in DOCA_IMAGE_SEEDS:
            exists = conn.execute(
                text("SELECT id FROM doca_software_images WHERE version = :v"),
                {"v": drow["version"]},
            ).first()
            if exists is None:
                conn.execute(
                    text(
                        "INSERT INTO doca_software_images "
                        "(version, package_name, description, is_default, target) "
                        "VALUES (:version, :package_name, :description, :is_default, :target)"
                    ),
                    drow,
                )
                doca_seeded += 1

    return {"bnk_releases": bnk_seeded, "doca_images": doca_seeded}


def seed_initial_data(engine) -> None:
    """Idempotent seeds for tables that carry admin-managed catalog data.

    Mirrors the inserts in:
      - alembic/versions/v2_063_seed_initial_bluefield_image.py
      - alembic/versions/v2_069_bf_conf_templates_and_uplink.py
      - alembic/versions/v2_110_seed_doca_images.py
      - alembic/versions/v2_132_add_bnk_release_registry.py
      - alembic/versions/v2_163_seed_bnk_241_release_registry.py

    Sourcing the bf.conf template content from
    `alembic/seed_data/*.conf` keeps a single source of truth.
    """
    import os

    from sqlalchemy import text

    bfb_filename = "bf-bundle-2.9.2-32_25.02_ubuntu-22.04_prod.bfb"
    bfb_base_url = "https://content.mellanox.com/BlueField/BFBs/Ubuntu22.04"
    bf_templates = [
        (
            "Uplinks via LAG (bond0)",
            "bf_template_lag.conf",
            "F5/Nvidia RCP RA with LACP based LAG uplinks",
        ),
        (
            "Uplinks via p0/p1 (no LAG)",
            "bf_template_nolag.conf",
            "VLAN interfaces attached p0 and/or p1 uplinks",
        ),
    ]
    seed_dir = os.path.join(os.path.dirname(__file__), "alembic", "seed_data")

    with engine.begin() as conn:
        existing = conn.execute(
            text("SELECT id FROM bluefield_software_images WHERE doca_version = :dv AND host_os = :os AND host_arch = :arch"),
            {"dv": "2.9.2", "os": "ubuntu", "arch": "arm64"},
        ).first()
        if existing is None:
            conn.execute(
                text(
                    "INSERT INTO bluefield_software_images "
                    "(image_filename, base_url, doca_version, doca_package, "
                    " host_os, host_os_version, host_arch, doca_host_url, "
                    " is_default, notes) "
                    "VALUES (:fn, :url, :dv, :dp, :host_os, :host_os_version, :host_arch, :doca_host_url, :d, :notes)"
                ),
                {
                    "fn": bfb_filename,
                    "url": bfb_base_url,
                    "dv": "2.9.2",
                    "dp": "doca-all",
                    "host_os": "ubuntu",
                    "host_os_version": "22.04",
                    "host_arch": "arm64",
                    "doca_host_url": "https://www.mellanox.com/downloads/DOCA/DOCA_v2.9.2/host/doca-host_2.9.2-012101-24.10-ubuntu2204_arm64.deb",
                    "d": True,
                    "notes": "DOCA 2.9.2 LTS — BNK 2.2 tested. Host: doca-all 2.9.2, DPU: bf-bundle 2.9.2",
                },
            )
            print(f"   • seeded bluefield image: {bfb_filename}")
        else:
            print(f"   • bluefield image already present: {bfb_filename}")

        for name, filename, description in bf_templates:
            existing = conn.execute(
                text("SELECT id FROM bf_conf_templates WHERE name = :name"),
                {"name": name},
            ).first()
            if existing is not None:
                print(f"   • bf.conf template already present: {name}")
                continue
            seed_path = os.path.join(seed_dir, filename)
            with open(seed_path, encoding="utf-8") as f:
                content = f.read()
            conn.execute(
                text(
                    "INSERT INTO bf_conf_templates "
                    "(name, description, content, matching_bnk_version) "
                    "VALUES (:name, :desc, :content, NULL)"
                ),
                {"name": name, "desc": description, "content": content},
            )
            print(f"   • seeded bf.conf template: {name}")

        counts = seed_catalog_release_baselines(conn)
        print(
            f"   • catalog release baselines: {counts['bnk_releases']} BNK release row(s), "
            f"{counts['doca_images']} DOCA image row(s)"
        )

if __name__ == "__main__":
    try:
        success = init_database()
        sys.exit(0 if success else 1)
    except Exception as e:
        print(f"\n❌ Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
