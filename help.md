# Recorder

Enregistre un flux MXL (vidéo + N pistes audio) vers un fichier. Profils codec broadcast, segmentation automatique, nommage par template, bibliothèque de clips.

## Interface : exploitation, réglages, préréglages

La page ne garde que l'**exploitation** : source, **nom du prochain enregistrement** (modifiable), état, durée, espace restant, REC / STOP, bibliothèque, et le **préréglage** appliqué (« modifié » s'il a été retouché depuis). Tous les réglages techniques sont dans la fenêtre **Réglages…**.

- **Préréglage** = profil, segmentation, boucle, fichier lisible, audio et timecode. Le nom du prochain enregistrement et le **bin** n'en font PAS partie (ils sont propres à chaque recorder ; un bin appartient à un projet, un préréglage s'applique à des recorders de projets différents et s'exporte entre serveurs). Enregistrer, appliquer, supprimer, exporter / importer entre serveurs : fenêtre Réglages.
- **Appliquer** n'interrompt jamais un enregistrement : le réglage vaut pour le suivant.
- Onglet **Tous les recorders** : un tableau (source, nom du prochain fichier modifiable dans la cellule, préréglage et écart, état, durée, espace). Sélection multiple : appliquer un préréglage, changer le bin (ceux du projet du recorder ouvert, et les bins globaux ; un recorder d'un autre projet est refusé), REC / STOP groupés.
- **Créer plusieurs…** : préréglage, nombre, nœud, modèle de nom (`{n}` = numéro) et sources (une par ligne, `vidéo[, audio]`) ; un recorder par source, le même préréglage partout.
- **Macros** : action « Régler » (tous les réglages d'un préréglage, plus nom et bin), « Appliquer un préréglage » (rappel du store), et `start` accepte nom et bin (identifiant du bin, 0 = aucun). **REC (bascule)** : un seul geste pour une touche de pupitre — lance l'enregistrement s'il est arrêté, l'arrête s'il tourne ; la touche s'allume selon l'état réel (sur l'ATEM, son nom finit par ON / OFF). États lisibles : préréglage, bin, nom, durée, espace libre.

## Sources

Les sources vidéo et audio sont câblées depuis la page **Câbles** (hot-wire). L'UI affiche les sources actives avec leurs infos de format (résolution, fps, chroma, canaux).

## Profils codec

| Famille | Profils |
|---------|---------|
| H.264 / FFV1 | Proxy (8 Mb/s), Mezzanine (50 Mb/s), Archive (lossless) |
| Apple ProRes | Proxy, LT, 422, HQ, 4444 |
| Avid DNxHD / DNxHR | SQ (115 Mb/s), HQ (175 Mb/s) — **1080 uniquement** ; HQX = DNxHR HQX 10 bits, toute résolution |

> **DNxHD SQ/HQ** : débits nominaux à 25 i/s. À 50 i/s, ffmpeg prend le profil Avid de la cadence et le débit **double** (≈ 240 / 365 Mb/s). Hors 1920×1080, ffmpeg refuse : l'enregistrement s'arrête et l'erreur s'affiche.

Chaque profil doit tenir le **temps réel** sur les cœurs du conteneur. Un profil trop lent ne bloque rien : des trames entières (image et son ensemble) sont jetées, comptées et affichées.

## Flux audio multiples

Configurer le nombre de flux audio au déploiement (1 à 8). Chaque flux est câblé indépendamment et enregistré comme une piste audio séparée dans le fichier de sortie.

## Calage image / son et continuité

Le recorder lit les flux **par index de temps** : pour chaque trame, il prend l'image et exactement les échantillons audio de la même tranche de temps, sur chaque piste. Le son et l'image d'un fichier sont donc **calés par construction**, quels que soient les retards des sources ou de l'encodeur.

Ce qui manque est **remplacé, jamais sauté** — et affiché sous le transport :
- source vidéo absente → la dernière image est répétée (**trames répétées**) ;
- source audio absente → silence (**secondes de silence** par piste) ;
- encodeur trop lent → trames entières jetées (**trames jetées**) ; le fichier raccourcit mais reste calé.

## Pistes audio

Chaque entrée audio porte 8 canaux. **Pistes audio** choisit comment ils sont rangés dans le fichier : **Multicanal** (une piste par entrée, défaut), **Stéréo** (paires 1-2, 3-4… ; un canal seul reste mono si leur nombre est impair) ou **Mono** (une piste par canal). **Canaux par entrée** limite l'enregistrement aux N premiers canaux (1 à 8). L'aperçu indique le nombre de pistes du fichier. Même réglage pour tous les conteneurs (MOV, MP4, MKV, MXF) ; le format **Avid** est toujours en mono. Réglable aussi au démarrage par macro (`audio_layout`, `audio_channels`).

## Segmentation et nouveau clip

Découper l'enregistrement en fichiers de durée fixe : 10 min, 30 min, 1h, ou désactivé. Le changement de fichier se fait sur une **frontière de trame**, sans trou : mis bout à bout, les fichiers forment un flux continu, et le timecode de chacun suit celui du précédent.

**Nouveau clip** (et l'action de macro « coupe ») clôt le fichier en cours et enchaîne sur un nouveau de la même façon, sans perdre une trame.

## Boucle

**Boucle** ne garde que les N dernières minutes : l'enregistrement est découpé automatiquement et les fichiers qui sortent de la fenêtre sont effacés. **Sauvegarder la boucle** clôt le fichier en cours (sans trou) et déplace les fichiers de la fenêtre dans un dossier daté `boucle_…` : ils ne seront plus effacés. Utile pour revenir sur un événement après coup.

> La rétention vaut aussi après un redémarrage du recorder : les segments d'une boucle précédente sortis de leur fenêtre sont supprimés au redémarrage et à chaque nouveau segment. Seuls ceux de CE recorder (sidecar), dans les dossiers où il écrit ; une boucle sauvegardée n'est jamais touchée.

## Lisible pendant l'enregistrement

Un MP4 ou un MOV classique n'a son index qu'à la fin : on ne peut ni le monter ni le relire tant qu'il n'est pas clos. **Lisible pendant l'enregistrement** écrit un fichier qu'on peut ouvrir pendant qu'il grossit — pour monter en cours d'enregistrement (Edit While Ingest) ou le relire en différé dans un player :

- **MOV** : MOV fragmenté, un fragment par seconde. C'est le format le plus léger pour la relecture dans le player.
- **MXF** : MXF OP1a « growing », le format attendu par la plupart des logiciels de montage broadcast. Il est écrit par **bmx** (BBC) avec une partition indexée par seconde : un logiciel de montage voit l'enregistrement avancer seconde par seconde. Le son y est en pistes **mono** (8 par entrée audio).

- **AVID** : le format « growing » natif d'Avid (OP-Atom), pour **DNxHD SQ et HQ** seulement. Un fichier par piste (`<clip>_v1.mxf` pour l'image, `<clip>_a1.mxf`… un par canal audio), écrits dans `Avid MediaFiles/MXF/<recorder>.1/` à la racine du stockage média : monté comme un volume sur le poste, Media Composer les indexe de lui-même et affiche « Capture in Progress » pendant l'enregistrement. Le nom de bande est celui du recorder. Les sous-dossiers du modèle de nom sont aplatis (Media Composer ne regarde pas plus bas). En boucle, « Sauvegarder la boucle » range les clips dans un dossier frère `<recorder>.boucle_<date>/`, toujours visible de Media Composer. Le player ne suit pas un clip Avid en cours ; il le relit une fois clos.

Formats possibles selon le profil : **H.264** (Proxy, Mezzanine) → MOV seulement (un MXF H.264 en cours d'écriture fait planter le décodeur MXF de GStreamer au seek) ; **ProRes**, **DNxHD** et **DNxHR HQX** → MOV ou MXF ; **FFV1** (Archive) → MXF seulement. bmx ne sait pas emballer le FFV1 ni le DNxHR : leur MXF est écrit par ffmpeg, avec un index bien moins fréquent (toutes les 5 s en FFV1 à 50 i/s) — `/status.mxf_writer` dit qui écrit quoi. Un choix impossible est refusé avec un message, jamais remplacé en silence ; dans l'interface, un format indisponible est grisé.

Pendant l'écriture, le sidecar `<fichier>.xml` porte `<status>recording</status>` et la durée atteinte, mise à jour chaque seconde ; il passe à `closed` quand le fichier est finalisé. C'est ce que lit le player pour suivre le fichier.

> Monter un fichier en cours d'écriture dépend aussi du logiciel de montage (rafraîchissement des « growing files ») : à vérifier avec le vôtre.

## Où vont les fichiers : la base des médias, et un bin au choix

Il n'y a **pas de dossier** à choisir : en local, un clip se retrouve par la base des médias, pas par le disque. Chaque clip entre dans la base dès le début de l'enregistrement, dans le **projet** du recorder ; réglez un **bin** (fenêtre Réglages → Bin) pour l'y ranger aussi. Le bin est celui choisi au moment de lancer l'enregistrement ; un clip retiré du bin ensuite n'y est pas remis. Seuls les bins ordinaires (pas les bins intelligents), globaux ou du projet du recorder, sont proposés. Sur le disque, le recorder écrit dans un dossier à son nom, géré par le système (l'emplacement exact figure dans la fiche Infos → Emplacements). En **Avid**, l'arborescence reste celle qu'impose Media Composer. Enregistrer sur un serveur distant ou un disque externe — où un dossier aura de nouveau un sens — viendra à part.

## Nommage

Template avec variables : `%date%` (YYYYMMDD), `%heure%` (HHMMSS), `%n%` (compteur). Exemple : `tournage_%date%_%heure%` → `tournage_20260531_141500.mp4`.

**Code du média** : chaque fichier reçoit à la fin de son nom le code de son média (les 6 premiers caractères de son identité ; 8 dans le cas rare où un autre média occupe déjà ce nom) : `tournage_20260531_141500__3f9a1c.mp4`. Le reste du nom suit le modèle. En Avid, le code va sur la base du clip, avant le suffixe de piste (`<clip>__3f9a1c_v1.mxf`, `<clip>__3f9a1c_a1.mxf`…) ; le **nom du clip** vu par Media Composer reste sans code. Partout dans l'interface, c'est le **nom du média** qui s'affiche (sans code) ; le nom de fichier complet est dans la fiche Infos → Emplacements. Un enregistrement écrit directement sur un **stockage réseau** ne reçoit pas de code (le monteur voit le nom du modèle tel quel). Le code est retiré quand le fichier sort du nœud (export de projet, téléchargement).

## Timecode

Source du timecode enregistré (`tc_source`) : **zéro** (compteur depuis le début du fichier), **ANC** (timecode lu dans le flux ancillaire câblé, ex. celui d'un player) ou **PTP** (heure du jour de l'horloge de référence).

## Entrelacé

Un flux entrelacé (1080i…) est enregistré **tel quel**, sans désentrelacement : les champs sont ré-entrelacés en trames fichier et le fichier est marqué entrelacé (ordre de champ conservé). Le progressif est inchangé.

## Bibliothèque

La section bibliothèque liste les clips enregistrés avec durée, taille et date. Le clip en cours d'enregistrement est marqué **live**. Un clip peut être **supprimé** depuis la bibliothèque
(action irréversible — le fichier est effacé du stockage).

Chaque clip écrit son **identité** dans son sidecar : la base des médias l'importe d'elle-même, dès le début de l'enregistrement, dans le projet du recorder. La bibliothèque est la bibliothèque commune (bins, recherche, fiche Infos) ouverte sur les clips du recorder. Si la création automatique des proxys est activée (Réglages → Médias → Base des médias), un proxy de lecture est demandé à la fermeture du clip.

## Journal (diagnostic)

`log_level` (défaut « Événements ») : les événements marquants (démarrage/arrêt d'enregistrement,
changement de format d'entrée, reconnexion, repli sur un chemin dégradé) sont toujours écrits ;
passer en « Détaillé » ajoute un journal par trame — à n'activer que le temps d'un diagnostic, le
journal Docker n'est pas roté. Réglable à chaud (`/log_level`, sans redéploiement) ou en persistant
(config_schema, survit au redéploiement).

## Notes

- Le conteneur doit être associé à un projet : ses clips y entrent, et ses bins sont proposés
- Un « / » dans le modèle de nom n'ouvre pas de sous-dossier : il devient « _ » dans le nom
- **ProRes 4444** est enregistré en 4:4:4 10 bits **sans canal alpha** (le recorder ne câble qu'une entrée vidéo)
- Chaque piste audio porte les **8 canaux** de son flux
