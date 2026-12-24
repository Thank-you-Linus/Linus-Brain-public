# Linus Brain

**L'activité de chaque zone de votre maison, et un éclairage automatique que vous activez zone par zone.**

Linus Brain suit l'activité de vos zones à partir de vos capteurs et, si vous l'activez, allume et
éteint leurs lumières. Ce qu'il fait dès le jour 1, après 4 semaines de données, et ce qui n'est pas
encore disponible : [la promesse](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMESSE.md).

## ✨ Disponible dès le jour 1

- 📊 **Activité par zone** : quatre niveaux d'activité (vide, inactive, mouvement, occupée), à
  partir de vos détecteurs de mouvement, de présence et de vos lecteurs multimédias
- 💡 **Éclairage automatique** par zone, **désactivé par défaut**, à activer zone par zone
- ✋ **Lumière éteinte à la main respectée** jusqu'à ce que la zone soit vide
- 🎚️ **Luminosité d'allumage** réglable par zone
- 🌗 **Seuil d'obscurité** réglable dans les options (20 lx par défaut)
- 📈 **Diagnostics et synchro** pour suivre le fonctionnement
- 🔌 **Fonctionnement sans cloud** : le suivi d'activité et l'éclairage continuent si le cloud
  Linus est injoignable

## 📋 Prérequis

- Home Assistant 2024.12.0 ou plus récent
- Entités assignées à des zones dans Home Assistant
- Accepter le [Contrat de confiance](https://thankyou-linus.com/contrat-de-confiance-linus-brain/) à
  l'installation : la connexion au cloud Linus est incluse, aucune adresse ni clé à saisir

## 🚀 Installation

1. Installer via HACS
2. Redémarrer Home Assistant
3. Paramètres → Appareils et services → Ajouter « Linus Brain »
4. Lire et accepter le Contrat de confiance

## 📚 Documentation

[Présentation complète sur le dépôt public](https://github.com/Thank-you-Linus/Linus-Brain-public#readme)
