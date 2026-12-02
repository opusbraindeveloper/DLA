# La vision initiale de DLA

[English](vision.md) · [Español](vision.es.md) · [Français](vision.fr.md) · [Português](vision.pt.md)

## Un seul champ pour plusieurs types de téléchargement

DLA est né de l’idée d’un gestionnaire de téléchargement moderne dans l’esprit de JDownloader. On colle une URL, on clique sur **Review** et l’interface s’adapte à son contenu. Une vidéo peut afficher un titre, une miniature, une qualité et un type de fichier. Une page publique peut présenter une galerie de photos, GIF, pistes audio ou pièces jointes. Les liens directs et les dossiers partagés publics peuvent présenter leurs fichiers. L’utilisateur choisit les éléments à enregistrer, leur destination et les retrouve dans une bibliothèque locale.

## Pourquoi la première version se concentre sur YouTube

Chaque source exige des règles de détection et de transfert adaptées. Certaines pages chargent les fichiers en JavaScript. Des liens expirent après la prévisualisation. Les fournisseurs changent leurs pages, limitent l’accès ou livrent séparément le son et l’image. Pour annoncer une source comme compatible, il faut vérifier le fichier effectivement enregistré.

Après l’échec d’un téléchargement YouTube simple pendant les essais, le projet a donné la priorité à ce parcours complet. La version Ubuntu 24.04 télécharge une vidéo YouTube publique à la fois, avec titre, miniature, choix de la qualité et du dossier, téléchargement et bibliothèque. Deux téléchargements publics ont été testés sur le paquet installé et retrouvés après redémarrage. Les galeries, les lots, les autres fournisseurs et les autres plateformes demandent leur propre validation. [Version publiée](https://github.com/opusbraindeveloper/DLA/releases/tag/v0.3.0-dev16-youtube4)

## Tout le monde peut poursuivre DLA

Vous pouvez créer un fork, réaliser la vision initiale, explorer une autre direction ou publier votre propre version. La **licence MIT** permet l’utilisation, la modification et la redistribution, y compris à des fins commerciales. Conservez les mentions de droit d’auteur et de licence dans les copies ou parties substantielles. Cette autorisation découle de la licence. Les composants tiers et les fichiers téléchargés conservent leurs propres conditions. [Licence du projet](../LICENSE) · [Code de la version publiée](https://github.com/opusbraindeveloper/DLA/tree/v0.3.0-dev16-youtube4)

[Guide de compilation et de reprise (EN / ES)](continuity.md)
