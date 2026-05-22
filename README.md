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

## Utilisation

```powershell
python denonce.py
```

1. Une fenêtre Tkinter s'ouvre avec les derniers appels.
2. Sélectionner l'appel à dénoncer, OK.
3. Un navigateur Chromium s'ouvre sur le formulaire SECO avec les champs
   pré-remplis. Vérifier, compléter (consentement, captcha éventuel) et soumettre.
4. Appuyer sur Entrée dans le terminal pour fermer le navigateur.

## Notes

- Le script ignore les avertissements HTTPS (certificat auto-signé de la box).
- Si la connexion headless à la box échoue, il retombe automatiquement en mode
  visible pour faciliter le diagnostic.
- Les sélecteurs des champs SECO utilisent le texte des labels (français). Si
  le formulaire SECO change, ajuster les chaînes dans `open_prefilled_seco()`.
- Attention, le mot de passe et les données personnelles de l'utilisateur sont stockés en clair sur le disque dans le fichier config.json.
