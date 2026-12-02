# Licence scope and third-party components

The root MIT licence applies to the original DLA code, original project
documentation, original artwork and original packaging/test helpers. It does
not replace the notices or licences of included interpreters, dependencies,
upstream licence texts, third-party source excerpts or external components.
It grants no rights to third-party trademarks or downloaded content.

The private Linux package includes CPython, selected Python distributions,
PyInstaller runtime material, PyGObject bindings and GI typelibs. GTK/WebKit
native libraries and their system resources remain external distribution
dependencies. Build-only tools are identified separately; their presence in
the build environment does not mean their entire contents ship in DLA.

`packaging/native-linux/inventory.py` inspects actual payload and embedded
archives, maps their source inputs and records exact hashes. `notices.py`
copies the corresponding texts and emits a CycloneDX inventory. The Debian
builder verifies the notices against the exact payload before copying them
to both the standalone application directory and `/usr/share/doc/dla-native-poc`.

Generated text copies and a schema-valid SBOM are evidence, not a declaration
that every redistribution obligation is satisfied. Exact native-file licence
applicability, corresponding-source availability, PyGObject replacement/rebuild
arrangements and final release review remain mandatory. No public release has
been authorized or published.

See `docs/legal/license-decision.md` for the first-party decision and
`research/packaging/dev12-notices-audit.md` for the reviewed native and Python
inputs. Each generated notice directory contains a readable index and exact
text hashes; upstream copyright statements remain intact.
