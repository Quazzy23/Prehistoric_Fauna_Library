# 🦕 Prehistoric Fauna Library (PFL)

**Prehistoric Fauna Library** is a scientifically driven ETL pipeline and 3D asset management ecosystem for reconstructing prehistoric fauna in Blender 5.1. It combines a Wikipedia-based research pipeline, a master species catalog, and a collaborative DAM workflow for skeletal reconstructions, meshes, textures, and rigs.

> **Status:** 🚧 Under Development (Phase: Code Infrastructure & Logic)

## 🌍 The Vision
The Prehistoric Fauna Library is an unprecedented attempt to build the ultimate, highly organized, and constantly updated 3D library of prehistoric animal species.

The ultimate goal is not just to model dinosaurs, but to create a **foundational 3D ecosystem for paleoart and paleontology**. Once populated, PFL will let users generate biome-specific or clade-specific collections. For example, filtering by the "Hell Creek Formation" or "Tyrannosauridae" and automatically assembling a perfectly scaled, scientifically rigorous 3D environment ready for posing, rendering, and research.

Every reconstruction in this library is governed by the highest standards of paleoaccuracy, driven by the latest scientific literature. This is a project where art is strictly guided by data.

## 🤝 Call for Collaborators
The project is currently in the infrastructure and coding phase, but it is built to support a large-scale, collaborative production pipeline.

In the future, we will be actively seeking top-tier paleo-enthusiasts and professionals to join the team:
* **Skeletal Illustrators** — accurate orthographic references.
* **3D Modelers** — scientifically accurate base meshes and retopology.
* **Texture Artists** — realistic skin, feathers, and materials.
* **Riggers** — robust, animation-ready armatures.

If you share our passion for absolute paleoaccuracy, keep an eye on this project.

## 🏗 Global Architecture
PFL follows a **Top-Down** architecture: scientific data dictates the production environment.

1. **Scientific Core** — an automated Wikipedia pipeline extracts taxonomy, geological ranges, authors, and species statuses, audits changes, and produces research tables in `research_data/<mode>/`.
2. **Master Catalog** — `catalog/<mode>.json` is the source of truth for every species. It merges research fields with production state (claims, specimens, measurements, stage authors) and feeds the SQLite research projection.
3. **Production DAM** — `scripts/pfl.py` is the artist/curator interface: claim a species, work in Blender, submit, review, approve. Validation checks geometry, references, and BioMass metrics before anything enters storage.
4. **Transport** — archives are packed into `.tar.zst` and pushed to local `storage_mock/` or a Hugging Face dataset; previews are stored as `.webp`.

## 🚀 Quick Start
See **`readme.txt`** for the full setup and usage guide.

## 👥 Authors & Credits
* **Project Lead:** Quazzy ([@Quazzy23](https://github.com/Quazzy23))
* **Development:** Created with the support of Google AI Gemini and Deepseek.
