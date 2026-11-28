# neglecteddiseases.gov, rebuilt from the Wayback Machine

A static, read-only copy of neglecteddiseases.gov, the site of USAID's Neglected Tropical Disease Program, rebuilt
from Wayback Machine copies. Live on the studio at https://wayback-labs.sf.archive.org/neglecteddiseases/.

- The site was replaced by a "maintenance" notice on Jan 31, 2025 (first archived 23:10 UTC) and no longer resolves
  (checked Nov 28, 2026). Every page and file here is the newest good copy archived before that notice, from the
  WordPress site (Sept 2020 on).
- Links to things not held, and to other sites, go to the Wayback Machine. Visitor-tracking scripts removed.
  Each page gets a banner with its capture date and Wayback link. Search is Pagefind.

```
tools/studio.sh deploy   # code to /opt/services/neglecteddiseases/app, venv
tools/studio.sh index    # capture index -> data/index.tsv
tools/studio.sh fetch    # newest good copy of every page/file -> data/raw (resumable: data/manifest.json)
tools/studio.sh build    # rewrite links + banner + Pagefind -> public (swapped in when done)
```

Studio service `neglecteddiseases` (static, port 8395). Made by Claude (Anthropic) at the direction of Mark Graham,
Internet Archive. A Wayback Machine Labs experiment; not affiliated with USAID. Contact: info@archive.org.
