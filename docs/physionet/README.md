# PhysioNet project description (frozen version)

`descripcion_physionet_es.md` is the reference version of the FakeNex project description for PhysioNet, in Spanish,
frozen on 2026-11-20 from the working document (Claude Doc, tab "Español", revision 475). The three diagrams of the
document are in `figures/` as PNG renders and are linked from the text; apart from that and the title line, the text is
the document's Markdown export unchanged.

`SHA256SUMS` holds the SHA-256 of the description and of each figure. To check that a copy is this version:

```bash
cd docs/physionet && sha256sum -c SHA256SUMS
```

Reference hash of the description (SHA-256):

```
f7772405d8c9313cf241bf1de6b9f72b1aadead667762866bc6df641d63ba921  descripcion_physionet_es.md
```

Any later edit of the description is a new version: export it again, replace the files and regenerate `SHA256SUMS`
(`sha256sum descripcion_physionet_es.md figures/*.png > SHA256SUMS`).
