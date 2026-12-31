# Ximbo 🎧

Bot musique à créer dans Bot Panel (**Nouveau bot › Modèle : Ximbo**). Un membre tape **`/ximbo on`** dans le clavardage de son vocal (ou clique sur **« Créer mon bot musique »**) : Ximbo le rejoint et lui ouvre un **salon privé** pour contrôler le bot. Il y écrit un titre ou colle un lien Spotify, Deezer ou YouTube (playlists et albums aussi), et peut inviter d'autres personnes à contrôler.

C'est un **Bot NG** (dossier `botng/`) avec le plugin **ximbo** installé d'office. Tu peux lui ajouter d'autres plugins dans l'onglet Plugins.

## Démarrer

1. [Developer Portal](https://discord.com/developers/applications) › ton application :
   - **Bot › Reset Token**, copie le jeton ;
   - **Bot › Privileged Gateway Intents** : active **Message Content Intent** (pour lire les titres écrits dans les salons).
2. Spotify : rien à faire, les liens et les titres écrits sont cherchés sur Spotify sans clé d'API. Facultatif : avec ta propre clé, les titres écrits passent par l'API officielle. [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) › **Create app** (Redirect URI : `http://127.0.0.1:8888/callback`, coche **Web API**), copie le **Client ID** et le **Client secret**. Depuis février 2026, le compte qui crée l'app doit avoir **Spotify Premium**.
3. Bot Panel › **Nouveau bot** › modèle **Ximbo**, avec **1024 Mo de RAM** au moins (Lavalink roule en Java dans le bot).
4. Onglet **Variables** : `DISCORD_TOKEN`. Onglet **Plugins › Ximbo** (facultatif) : `XIMBO_SPOTIFY_ID` et `XIMBO_SPOTIFY_SECRET`.
5. Démarre le bot. **Le premier démarrage prend quelques minutes** : il télécharge Java et Lavalink (~200 Mo, une seule fois). `/ximbo-statut` montre où il en est.
6. Invite le bot avec les permissions : Voir les salons, Envoyer des messages, Intégrer des liens, Gérer les messages, Lire l'historique, **Gérer les salons**, **Gérer les rôles**, Se connecter, Parler.
7. **Options du bot › Ximbo** : coche « Ximbo activé ». Ensuite, `/ximbo on` dans le clavardage de n'importe quel vocal ; `/ximbo-panneau` publie aussi le bouton dans un salon.

## Commandes

| Commande | Ce qu'elle fait |
|---|---|
| `/ximbo on [recherche]` | Dans le clavardage d'un vocal : Ximbo rejoint ce vocal, ouvre ton salon de contrôle et peut lancer un titre ou une playlist tout de suite |
| `/ximbo off [garder_salon]` | Arrête la musique et ferme ton salon (ou le garde) |
| `/ximbo inviter @membre` · `/ximbo retirer @membre` | Donne ou retire le contrôle |
| `/ximbo jouer recherche [melanger] [ensuite]` | Ajoute un titre, un album ou une playlist, avec suggestions pendant que tu tapes |
| `/ximbo file` | La file d'attente |
| `/ximbo playlist sauver · charger · liste · supprimer` | Tes playlists perso (titre en cours + file), gardées d'un serveur à l'autre |
| `/ximbo-panneau` · `/ximbo-fermer` · `/ximbo-statut` · `/ximbo-compte` | Bouton « Créer mon bot musique », fermer son salon, état du lecteur, connecter un compte Google pour YouTube |

Dans le clavardage du vocal, une **carte « en lecture »** montre le titre, la suite et qui contrôle, avec trois boutons pour tout le monde : **🙋 Demander le contrôle** (le propriétaire accepte ou refuse dans son salon), **⏭️ Voter pour passer** (la moitié des gens du vocal suffit ; un contrôleur passe tout de suite) et **📜 File**.

## Ce qu'il fait

- Un salon de contrôle privé par membre, avec un **lecteur en image** à jour en direct : pochette, titre, artiste, qui a demandé la chanson, volume, à suivre et progression, aux couleurs de la pochette. Les boutons 🔁 et ✨ deviennent verts quand la boucle ou l'autoplay sont activés. Option « Lecteur en image » dans la page Ximbo (désactivée : l'ancien lecteur en texte).
- Titres, playlists et albums **Spotify** et **Deezer**, YouTube, YouTube Music, SoundCloud, Twitch, Bandcamp, liens audio directs
- Boutons : ⏮️ ⏯️ ⏭️ ⏹️ 🔀, volume, boucle titre/file, ✨ autoplay (recommandations), 📜 file
- Filtres : bass boost, nightcore, vaporwave, 8D, karaoké
- **👥 Inviter** des amis à contrôler (ou ils le demandent avec 🙋), **❌ Fermer** le salon
- Playlists perso : `/ximbo playlist sauver` garde le titre en cours et la file (500 titres max, 25 playlists)
- Quitte le vocal quand il joue plus rien ou qu'il est seul
- Réglages par serveur (Options du bot) : catégorie des salons, rôle qui peut en créer, nombre max, recherche par défaut, volume

Un bot Discord est dans **un seul vocal par serveur** : si quelqu'un écoute déjà, les autres salons attendent qu'il soit libre.

## Bon à savoir

- Spotify et Deezer diffusent pas l'audio aux bots : Ximbo lit la liste des chansons (pour Spotify, par ses pages publiques, avec spotifyscraper, sans clé d'API ; l'API officielle donne plus les playlists aux nouvelles apps depuis février 2026), puis cherche chaque chanson sur YouTube **au moment de la jouer**. Le titre et l'artiste de Spotify décident de la vidéo, puis la durée la plus proche. S'il la trouve pas, Ximbo passe à la suivante au lieu de jouer une autre chanson. La suivante se prépare pendant que la courante joue.
- L'audio YouTube vient de **yt-dlp** (avec deno pour les défis JavaScript de YouTube, téléchargé par Ximbo au premier démarrage, ~45 Mo) : YouTube refuse l'audio au plugin youtube-source de Lavalink. Ximbo le relaie à Lavalink par un petit serveur local (`127.0.0.1:2334`, variable `XIMBO_RELAY_PORT`), alors les filtres, le volume et l'avance rapide marchent pareil. Les playlists Spotify doivent être **publiques**.
- yt-dlp se met à jour tout seul une fois par jour (YouTube change souvent), dans sa version **nightly** : c'est celle que yt-dlp recommande, et ses correctifs pour YouTube arrivent là avant la version normale. La nouvelle version sert tout de suite, sans redémarrer le bot.
- Chaque chanson est cherchée d'abord dans **YouTube Music** (le vrai enregistrement, avec le bon artiste et la bonne durée), puis sur YouTube si elle est pas là. Les covers, le karaoké et les versions accélérées sont jamais pris à la place de l'original, sauf si c'est ce que tu demandes : une chanson introuvable est passée.
- La vidéo choisie pour chaque chanson Spotify ou Deezer est gardée dans `data/plugins/ximbo/yt-dlp/videos.json` : une playlist rejouée, même après un redémarrage, refait pas ses recherches sur YouTube (moitié moins de demandes, donc moins de refus). Une vidéo retirée de YouTube depuis est cherchée de nouveau.
- **YouTube refuse tout** (« Sign in to confirm you're not a bot ») : Ximbo arrête la lecture, garde la file et le dit dans le salon. Il **réessaie tout seul** après 2, 4, 8, puis aux 15 minutes (une file à la fois), et reste dans le vocal tant que quelqu'un y est, même passé « Quitter après X minutes sans musique » ; le lecteur montre l'heure du prochain essai, et **⏯️** réessaie tout de suite. Dès que le son revient, toutes les files repartent. Option « Réessayer tout seul quand YouTube refuse le son » dans la page Ximbo. Il vérifie aussi aux heures si yt-dlp a sorti un correctif ; redémarrer le bot change rien. `/ximbo-statut` montre si YouTube refuse encore. **Pour que ça arrête pour de bon : connecte un compte Google (plus bas).**

## Connecter un compte Google (quand YouTube refuse)

YouTube demande parfois au bot de se connecter (« Sign in to confirm you're not a bot ») : il bloque la connexion Internet de la maison où roule le bot. Spotify continue de choisir les chansons ; le compte sert juste à ce que YouTube donne le son.

1. Crée un **compte Google juste pour le bot**, pas ton compte principal : YouTube peut bloquer un compte utilisé par un bot.
2. Installe l'extension **Get cookies.txt LOCALLY** (Chrome) ou **cookies.txt** (Firefox), et permets-lui de marcher en navigation privée (Chrome : `chrome://extensions` › Détails › « Autoriser en mode navigation privée » ; Firefox : Modules › l'extension › « Exécution dans des fenêtres privées »).
3. Ouvre une **fenêtre de navigation privée** et connecte-toi à YouTube avec ce compte.
4. Dans le même onglet, va à `https://www.youtube.com/robots.txt` (ce doit être le seul onglet privé ouvert).
5. Avec l'extension, exporte les cookies de youtube.com (format « Netscape », un fichier `.txt`, peu importe son nom).
6. **Ferme la fenêtre privée tout de suite**, sans retourner sur YouTube : sinon YouTube change les cookies et ceux du fichier marchent plus.
7. Dans Discord, fais **`/ximbo-compte`** et joins le fichier : Ximbo le garde, essaie YouTube tout de suite, te dit si ça marche et relance les files qui attendaient. Pas besoin de redémarrer.

(Ou dans Bot Panel › ton bot › **Fichiers** : téléverse le fichier à la racine du bot ; tout fichier `.txt` avec « cookie » dans son nom est pris, le plus récent qui est bon.)

`/ximbo-compte` sans fichier (et `/ximbo-statut`) dit si le compte est connecté. Les fins de ligne de Windows sont corrigées toutes seules. Si un jour YouTube refuse encore, le lecteur le dit : refais les étapes 3 à 7 (ou prends un autre compte).
- Une chanson introuvable ou illisible est annoncée dans le salon et Ximbo passe à la suivante.
- Tout ce que Lavalink télécharge est dans `data/plugins/ximbo/lavalink/` (yt-dlp et deno dans `data/plugins/ximbo/yt-dlp/`). Efface ces dossiers pour tout réinstaller.
