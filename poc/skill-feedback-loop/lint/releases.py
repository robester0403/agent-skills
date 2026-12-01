"""Release and CLI version dates (git tags; `npm view @elastic/cli time --json`)."""
import datetime as dt

D = dt.date.fromisoformat

# agent-skills tag dates (git for-each-ref creatordate); v0.8.0 from the history summary.
SKILL_RELEASE_DATES = {
    "v0.1.0": D("2026-03-13"), "v0.1.1": D("2026-03-16"), "v0.2.0": D("2026-03-24"),
    "v0.2.1": D("2026-04-03"), "v0.2.2": D("2026-04-14"), "v0.2.3": D("2026-04-16"),
    "v0.2.4": D("2026-04-24"), "v0.3.0": D("2026-05-28"), "v0.4.0": D("2026-08-27"),
    "v0.6.0": D("2026-09-04"), "v0.7.0": D("2026-10-28"), "v0.8.0": D("2026-11-25"),
}

CLI_VERSIONS = [
    ("0.1.0", D("2026-05-12")), ("0.1.1", D("2026-05-13")), ("0.2.0", D("2026-05-29")),
    ("0.3.0", D("2026-08-10")), ("0.4.0", D("2026-08-21")), ("0.5.0", D("2026-09-10")),
    ("0.6.0", D("2026-10-01")), ("0.7.0", D("2026-10-15")),
]


def cli_version_for(date: dt.date):
    """Newest CLI version published on or before `date`; None before the first release."""
    best = None
    for ver, published in CLI_VERSIONS:
        if published <= date:
            best = ver
    return best
