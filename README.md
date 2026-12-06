# Recorder — l'enregistreur de Bobi.Studio

*[English version](README.en.md)*

Enregistre un flux MXL, image et son, dans un fichier. Sous-module de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `plugins/recorder/`.

## Ce que ça fait

Une entrée vidéo, de 1 à 8 entrées audio et une entrée de timecode, câblées depuis la page Câbles. L'image et le son sont lus **par index de temps** : chaque trame prend exactement les échantillons de la même tranche de temps, sur chaque piste. Le fichier est donc calé par construction, quels que soient les retards des sources.

Ce qui manque est **remplacé, jamais sauté** : image répétée, silence, ou trame jetée si l'encodeur ne tient pas le temps réel. Chaque cas est compté et affiché.

L'entrelacé est enregistré tel quel, sans désentrelacement.

![Console du Recorder pendant un enregistrement](docs/console.png)

## Profils

| Famille | Profils |
| --- | --- |
| H.264 / FFV1 | Proxy (8 Mb/s), Mezzanine (50 Mb/s), Archive (sans perte) |
| ProRes | Proxy, LT, 422, HQ, 4444 |
| DNxHD / DNxHR | SQ, HQ (1080), HQX 10 bits (toute résolution) |

Conteneurs : MOV, MP4, MKV, MXF. Audio en pistes multicanales, stéréo ou mono, au choix.

## Lisible pendant l'enregistrement

Le fichier peut s'ouvrir pendant qu'il grossit, pour monter ou relire en différé :

- **MOV fragmenté**, un fragment par seconde : le plus léger, relu par le Player ;
- **MXF OP1a « growing »**, écrit par bmx avec une partition indexée par seconde : le format attendu par les logiciels de montage broadcast ;
- **MXF OP-Atom**, un fichier par piste, en DNxHD SQ et HQ.

Un fichier d'accompagnement XML dit l'état de l'enregistrement et la durée atteinte, mise à jour chaque seconde.

## Segmentation, nouveau clip et boucle

- **Segmentation** : un fichier toutes les 10 min, 30 min ou 1 h. Le changement se fait sur une frontière de trame : mis bout à bout, les fichiers forment un flux continu.
- **Nouveau clip** : clôt le fichier en cours et enchaîne sans perdre une trame.
- **Boucle** : ne garde que les N dernières minutes. **Sauvegarder la boucle** met la fenêtre de côté, pour revenir sur un événement après coup.

## Timecode

Compteur depuis zéro, timecode lu dans un flux ancillaire ST 2110-40 (celui d'un Player, par exemple), ou heure du jour de l'horloge PTP.

## Base des médias

Pas de dossier à choisir : chaque clip entre dans la base des médias dès le début de l'enregistrement, dans le projet du recorder, et dans un bac si on en a réglé un. Le nom suit un modèle (`%date%`, `%heure%`, `%n%`).

## Préréglages et exploitation

La page ne garde que l'exploitation : source, nom du prochain clip, durée, espace restant, REC et STOP. Les réglages techniques se rangent en **préréglages**, qu'on applique à plusieurs recorders d'un coup et qu'on exporte d'une installation à l'autre.

L'onglet **Tous les recorders** pilote un parc entier ; **Créer plusieurs…** déploie un recorder par source.

## Macros et contrôle externe

Huit actions sont publiées aux macros et aux déclencheurs — démarrer, arrêter, REC en bascule, nouveau clip, sauvegarder la boucle, appliquer un préréglage — et l'état se lit en condition : préréglage, bac, nom, durée, espace libre.

## Prérequis

Image média `bobi-media` sur le nœud. Le conteneur doit être associé à un projet.

## Ressources

Quatre cœurs épinglés, 2 Gio déclarés. Chaque profil doit tenir le temps réel sur ces cœurs.

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
