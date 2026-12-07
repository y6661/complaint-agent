"""Export A, standalone B and A+B source archives from committed files only."""
import argparse
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

A_BASELINE = "6a85f36d23cc7e755892aabdc8762b756ced4157"


def git(*args):
    return subprocess.check_output(("git", *args))


def branch_files(revision, prefixes=()):
    return [name for name in git("ls-tree", "-rz", "--name-only", revision, *prefixes)
            .decode("utf-8").split("\0") if name]


def export(output, label, revision, entries):
    file = output / f"complaint-agent-{label}.zip"
    # Fixed metadata plus Git content yields repeatable archives, without working tree data.
    with file.open("xb") as stream, ZipFile(stream, "w", ZIP_DEFLATED) as archive:
        for name, source in sorted(entries.items()):
            info = ZipInfo(f"complaint-agent-{label}/{name}", date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, git("show", f"{revision}:{source}"))
    return file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("dist"))
    parser.add_argument("--combined-ref", default="HEAD")
    parser.add_argument("--check-plan-b", nargs=2, metavar=("RESEARCH_REF", "STANDALONE_REF"),
                        help="compare the Plan B directory across three committed editions without exporting")
    options = parser.parse_args()
    if options.check_plan_b:
        revisions = [options.combined_ref, *options.check_plan_b]
        hashes = [git("rev-parse", f"{revision}:research/plan_b").decode().strip() for revision in revisions]
        if len(set(hashes)) != 1:
            parser.error("Plan B directory trees differ: " + ", ".join(f"{ref}={tree}" for ref, tree in zip(revisions, hashes)))
        print("Plan B directory tree " + hashes[0])
        return
    options.output.mkdir(parents=True, exist_ok=True)
    a = {name: name for name in branch_files(A_BASELINE)}
    combined = {name: name for name in branch_files(options.combined_ref)}
    portable = {name: name for name in branch_files(options.combined_ref, ("research/plan_b",))}
    portable.update({"README.md": "distribution/PLAN_B_STANDALONE.md",
                     "LICENSE": "LICENSE", "run-b.bat": "run-b.bat"})
    editions = (("A", A_BASELINE, a), ("B", options.combined_ref, portable),
                ("AB", options.combined_ref, combined))
    targets = [options.output / f"complaint-agent-{label}.zip" for label, _, _ in editions]
    if any(target.exists() for target in targets):
        parser.error("output already contains an edition archive; choose a new directory")
    for label, revision, entries in editions:
        print(export(options.output, label, revision, entries))


if __name__ == "__main__":
    main()
