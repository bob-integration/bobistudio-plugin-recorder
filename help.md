# Recorder

Enregistre un flux MXL (vidéo + N pistes audio) vers un fichier. Profils codec broadcast, segmentation automatique, nommage par template, bibliothèque de clips.

## Sources

Les sources vidéo et audio sont câblées depuis la page **Câbles** (hot-wire). L'UI affiche les sources actives avec leurs infos de format (résolution, fps, chroma, canaux).

## Profils codec

| Famille | Profils |
|---------|---------|
| H.264 / FFV1 | Proxy (8 Mb/s), Mezzanine (50 Mb/s), Archive (lossless) |
| Apple ProRes | Proxy, LT, 422, HQ, 4444 |
| Avid DNxHD | SQ (115 Mb/s), HQ (175 Mb/s), HQX (220 Mb/s) — **1080p uniquement** |

> **DNxHD** exige des combinaisons résolution × fps × bitrate standardisées Avid. Hors de ces combinaisons, ffmpeg refusera et le job échouera.

## Flux audio multiples

Configurer le nombre de flux audio au déploiement (1 à 8). Chaque flux est câblé indépendamment et enregistré comme une piste audio séparée dans le fichier de sortie.

## Segmentation

Découper l'enregistrement en fichiers de durée fixe : 10 min, 30 min, 1h, ou désactivé.

## Nommage

Template avec variables : `%date%` (YYYYMMDD), `%heure%` (HHMMSS), `%n%` (compteur). Exemple : `tournage_%date%_%heure%` → `tournage_20260531_141500.mp4`.

## Timecode

Source du timecode enregistré (`tc_source`) : **zéro** (compteur depuis le début du fichier), **ANC** (timecode lu dans le flux ancillaire câblé, ex. celui d'un player) ou **PTP** (heure du jour de l'horloge de référence).

## Entrelacé

Un flux entrelacé (1080i…) est enregistré **tel quel**, sans désentrelacement : les champs sont ré-entrelacés en trames fichier et le fichier est marqué entrelacé (ordre de champ conservé). Le progressif est inchangé.

## Mode tranche (latence réduite)

Sur une source publiée en mode tranche MXL, le recorder peut suivre l'image **au fil de l'arrivée des bandes** au lieu d'attendre l'image complète (paramètre `slice_mode` au déploiement, désactivé par défaut). Le fichier produit est strictement identique (mêmes images, mêmes timestamps) — seul le moment de la capture interne s'améliore de quelques millisecondes.

## Bibliothèque

La section bibliothèque liste les clips enregistrés avec durée, taille et date. Le clip en cours d'enregistrement est marqué **live**. Un clip peut être **supprimé** depuis la bibliothèque
(action irréversible — le fichier est effacé du stockage).

## Journal (diagnostic)

`log_level` (défaut « Événements ») : les événements marquants (démarrage/arrêt d'enregistrement,
changement de format d'entrée, reconnexion, repli sur un chemin dégradé) sont toujours écrits ;
passer en « Détaillé » ajoute un journal par trame — à n'activer que le temps d'un diagnostic, le
journal Docker n'est pas roté. Réglable à chaud (`/log_level`, sans redéploiement) ou en persistant
(config_schema, survit au redéploiement).

## Notes

- Le conteneur doit être associé à un projet pour accéder au bon dossier de stockage
- Les credentials filebrowser (stockage) sont persistés dans la config — ils survivent au redémarrage du conteneur
- **ProRes 4444** conserve un canal alpha dans le fichier produit, mais le recorder ne câble qu'une
  entrée vidéo (pas de Key séparée) : sauf source déjà porteuse d'alpha, le canal alpha du fichier
  sort opaque.
