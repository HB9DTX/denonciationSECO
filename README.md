# denonciationSECO

Script qui aide à dénoncer un démarchage téléphonique abusif au SECO.

Il récupère le journal d'appels de la box (Sagemcom F@st à `192.168.1.1`),
laisse choisir un appel du journal d'appel, puis ouvre le formulaire de plainte SECO dans un
navigateur visible, déjà pré-rempli — il ne reste qu'à vérifier et soumettre.

## Installation

```powershell
pip install playwright
python -m playwright install chromium
copy config.example.json config.json
# éditer config.json avec vos données personnelles + mot de passe de la box
```

`config.json` est listé dans `.gitignore` et ne sera pas committé.

Le formulaire eForm du SECO sépare désormais les champs : prénom/nom,
rue/numéro et NPA/localité sont distincts (voir `config.example.json`). Les
anciens fichiers `config.json` (clés combinées `name`, `street`, `npa_city`)
restent acceptés : le script les découpe automatiquement.

## Utilisation

```powershell
python denonce.py
```

1. Une fenêtre Tkinter s'ouvre avec les derniers appels. Seuls les appels
   **entrants** (reçus ou manqués) **non enregistrés dans vos contacts** sont
   sélectionnables — **numéro masqué compris** (le numéro restera alors à
   compléter à la main dans le formulaire). Les autres (appels sortants, contacts
   enregistrés, votre propre ligne) sont grisés et non dénonçables. Le numéro à
   dénoncer est lu dans la colonne « Contactez » (l'appelant), jamais dans la
   colonne « Numéro » (votre ligne).
2. Sélectionner l'appel à dénoncer, OK.
3. Un navigateur Chromium s'ouvre sur le formulaire eForm du SECO
   (`https://www.eform.admin.ch/#wbf-seco-beschwerdeformular`). Le script
   parcourt l'assistant (consentement → type de réclamation → données
   personnelles → détails de l'appel) et pré-remplit les champs. Vérifier,
   compléter ce qui reste (notamment « L'appel concernait une caisse maladie »
   et d'éventuelles pièces jointes), puis lancer l'aperçu et soumettre.
4. Appuyer sur Entrée dans le terminal pour fermer le navigateur.

## Notes

- Le script ignore les avertissements HTTPS (certificat auto-signé de la box).
- Si la connexion headless à la box échoue, il retombe automatiquement en mode
  visible pour faciliter le diagnostic.
- Le journal d'appels de la box est lu colonne par colonne (Type, Contactez,
  Date, Heure, Durée, Numéro). La direction (entrant / sortant / manqué) provient
  de l'icône (`sprite incoming-call` / `outgoing-call` / `missed-call`). Un appel
  manqué pré-coche « J'ai répondu à l'appel » sur « Non ».
- Le formulaire SECO est protégé par une **vérification de sécurité anti-robot**
  et par un **captcha** à l'envoi. Pour les franchir, le script ouvre le
  formulaire dans un **vrai navigateur installé** (Edge de préférence, sinon
  Chrome, sinon le Chromium intégré) en mode visible, avec un **profil dédié
  persistant** (`.browser_profile/`, ignoré par git). Conséquences :
  - À la **première** utilisation, une fenêtre « vérification de sécurité » peut
    s'afficher quelques instants (voire demander une interaction) : laissez-la se
    terminer. Le cookie de validation est mémorisé dans le profil, donc les fois
    suivantes sont directes.
  - À l'**envoi**, un **captcha** s'affiche : **résolvez-le vous-même**, puis
    soumettez. (Le script masque `navigator.webdriver`, sinon l'application
    envoie un jeton factice et l'envoi est refusé — 401 « Invalid or missing
    captcha ».)
  - Si le formulaire ne se charge pas (vérification non franchie ou service
    eform.admin.ch momentanément indisponible — HTTP 503), le script le signale
    et s'arrête au lieu de remplir un formulaire vide.
- « Pays » est une liste déroulante (`isceco-dropdown`) : il faut sélectionner
  l'option (et non saisir du texte), sans quoi l'envoi est refusé.
- Le formulaire eForm est une application Angular (composants web / shadow DOM).
  Le script remplit les champs via le texte des labels (français) et les
  boutons radio via leur identifiant (`name`/`id` du `formControlName`). Si le
  formulaire SECO change, ajuster les chaînes/identifiants dans
  `open_prefilled_seco()`.
- Attention, le mot de passe et les données personnelles de l'utilisateur sont stockés en clair sur le disque dans le fichier config.json.
