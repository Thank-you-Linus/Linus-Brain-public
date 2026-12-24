# Linus Brain pour Home Assistant

> **Ce que Linus Brain vous apporte dès le jour 1, après 4 semaines de données, et ce qui n'est pas encore disponible :** [la promesse](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMESSE.md) ([English](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMISE.md)).

[![License](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/LICENSE)
[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)

**Linus Brain** est une intégration personnalisée pour Home Assistant. Elle suit l'activité de
chaque zone de votre maison à partir de vos capteurs et, si vous l'activez zone par zone, pilote
l'éclairage automatique de ces zones.

---

## 🎯 Ce que fait Linus Brain aujourd'hui

Les fonctions ci-dessous sont **disponibles dès le jour 1** ; le détail de chacune est dans
[la promesse](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMESSE.md).

- 📊 **Activité par zone** : chaque zone passe par quatre niveaux d'activité (vide, inactive,
  mouvement, occupée), à partir de vos détecteurs de mouvement, de présence et de vos lecteurs
  multimédias.
- 💡 **Éclairage automatique** : allume les lumières d'une zone au mouvement quand il fait sombre,
  les éteint quand la zone se vide. **Désactivé par défaut** : un interrupteur par zone équipée de
  lumières, à activer zone par zone.
- ✋ **Lumière éteinte à la main respectée** : une lumière éteinte par autre chose que Linus Brain dans
  une zone qui n'est pas vide reste éteinte jusqu'à ce que la zone soit vide.
- 🎚️ **Luminosité d'allumage par zone** : réglable de 1 à 100 % (100 % par défaut) ; chaque allumage
  automatique de la zone se fait à cette valeur.
- 🌗 **Seuil d'obscurité** : 20 lx par défaut, réglable dans les options de l'intégration (« Seuil
  de luminosité pour obscurité ») ; c'est votre valeur que l'éclairage automatique utilise. Avec
  l'option « Utiliser l'élévation solaire » (activée par défaut), une zone est aussi sombre quand le
  soleil est à moins de 3° au-dessus de l'horizon.
- 📈 **Diagnostics et synchro** : date de la dernière synchronisation, état de la connexion au
  cloud, erreurs, zones surveillées, déclenchements des règles, et un bouton pour synchroniser
  maintenant.
- 🔌 **Fonctionnement sans cloud** : si le cloud Linus est injoignable, le suivi d'activité,
  l'éclairage automatique et les interrupteurs par zone continuent de fonctionner sur les données
  locales, et tout reprend seul au retour du cloud.

**Comment les règles visent vos appareils** : par des sélecteurs génériques, des types d'appareils
d'une zone (domaine, classe d'appareil, zone), pas des entités nommées ; la même règle vaut pour
chaque zone sans désigner d'entité.

**Après 4 semaines de données**, aucune fonction ne change aujourd'hui : Linus Brain fait au bout
de la phase d'apprentissage exactement ce qu'il fait le premier jour.

**Pas encore disponible** (aucune date promise) : seuil d'obscurité calculé pour votre foyer, règles
déduites de vos habitudes, règles apprises de vos gestes manuels (aujourd'hui, l'extinction à la main
suspend seulement l'éclairage automatique de la zone).

> Les entités groupe « mécaniques » (détection de présence par zone, groupe de toutes les lumières
> d'une zone) ne sont plus fournies par Brain : [Linus Dashboard](https://github.com/Thank-you-Linus/Linus-Dashboard)
> les fournit nativement, sans nécessiter Brain.

---

## 🔒 Contrat de confiance

Rien ne part vers le cloud Linus avant que vous acceptiez le
[Contrat de confiance](https://thankyou-linus.com/contrat-de-confiance-linus-brain/) : il décrit les
données envoyées et ce qui en est fait. La phase d'apprentissage commence à son acceptation et dure
28 jours ; Home Assistant l'affiche dans **Paramètres → Réparations** jusqu'à sa fin.

---

## 🚀 Installation

### Via HACS (dépôt personnalisé)

1. Ouvrir HACS → Intégrations
2. Menu à trois points → « Dépôts personnalisés »
3. Ajouter : `https://github.com/Thank-you-Linus/Linus-Brain-public` (catégorie « Intégration »)
4. Chercher « Linus Brain » et installer
5. Redémarrer Home Assistant

### Installation manuelle

1. Télécharger le dossier `custom_components/linus_brain` du
   [dépôt public](https://github.com/Thank-you-Linus/Linus-Brain-public)
2. Le copier dans `config/custom_components/` de votre Home Assistant
3. Redémarrer Home Assistant

**Puis :** Paramètres → Appareils et services → « Ajouter une intégration » → « Linus Brain ».

### Prérequis

- Home Assistant 2024.12.0 ou plus récent
- Des capteurs de mouvement, de présence ou des lecteurs multimédias assignés à des zones

### ⚙️ Rien à saisir

L'installation ne demande **ni adresse ni clé** : une seule étape, le Contrat de confiance à
accepter. L'intégration embarque l'adresse du cloud Linus et sa clé *publishable*, publique par
nature : elle n'ouvre rien seule, la sécurité par ligne (RLS) et la session anonyme de chaque foyer
font le reste. Au premier démarrage, le foyer obtient son identité sans clé (session anonyme,
enregistrement de l'installation, secret de récupération gardé localement).

Une entrée créée avant cette version, avec une adresse et une clé saisies, est migrée sur place au
démarrage suivant : entités, options, consentement et phase d'apprentissage sont gardés. Seule
exception : si l'adresse saisie n'était pas le cloud Linus, le Contrat de confiance est redemandé
avant tout envoi.

Le [README technique](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/README.md)
(en anglais) détaille les entités créées, les capteurs surveillés et le dépannage.

---

## 📄 Licence

Ce projet est sous licence MIT. Voir la [licence](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/LICENSE).

---

## 📞 Support

- **Signaler un problème** : [tickets du dépôt public](https://github.com/Thank-you-Linus/Linus-Brain-public/issues)
- **Tester la beta** : [guide du testeur](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/GUIDE-TESTEUR.md)

Créé avec ❤️ par [Thank-you-Linus](https://github.com/Thank-you-Linus) pour la communauté Home Assistant.
