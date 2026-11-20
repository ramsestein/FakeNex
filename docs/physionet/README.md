# PhysioNet project description (frozen versions)

This folder holds the frozen versions of the FakeNex project description for PhysioNet, exported from the working
document (Claude Doc):

| File | Language | Source | Frozen |
| --- | --- | --- | --- |
| `description_physionet_en.md` | English (submission version) | Tab "Tab 1", revision 24 | 2026-11-20 |
| `descripcion_physionet_es.md` | Spanish (reference version) | Tab "Español", revision 475 | 2026-11-20 |

The English version follows the sections of the PhysioNet software submission form, in order: Abstract, Background,
Software Description, Technical Implementation, Installation And Requirements, Usage Notes, Release Notes,
Acknowledgements and Conflicts Of Interest, followed by the References. The Discovery and code metadata tables at the
top are not part of the form body.

The three diagrams of each version are in `figures/` as PNG renders and are linked from the text (`*_en.png` for
English). Apart from those links, the title line and the removed byline, each text is the document's Markdown export
unchanged.

`SHA256SUMS` holds the SHA-256 of both descriptions and of every figure. To check that a copy is one of these versions:

```bash
cd docs/physionet && sha256sum -c SHA256SUMS
```

Reference hashes of the descriptions (SHA-256):

```
b33b1afcb0cca2b99a66fb5e7c71b01859b1b24a9cf466f3f18ea150bdc52cba  description_physionet_en.md
f7772405d8c9313cf241bf1de6b9f72b1aadead667762866bc6df641d63ba921  descripcion_physionet_es.md
```

Any later edit of a description is a new version: export it again, replace the files and regenerate `SHA256SUMS`
(`sha256sum description_physionet_en.md descripcion_physionet_es.md figures/*.png > SHA256SUMS`).
