# Guide du testeur de Linus Brain

*English version: [TESTER-GUIDE.md](TESTER-GUIDE.md)*

Ce guide vous accompagne pendant la beta de Linus Brain : installer la beta, activer l'éclairage
automatique d'une zone, savoir quoi observer et signaler un problème. Ce que Linus Brain fait, et ce
qu'il ne fait pas encore, est écrit dans la
[promesse de Linus Brain](https://github.com/Thank-you-Linus/Linus-Brain-public/blob/master/custom_components/linus_brain/PROMESSE.md) :
ce guide n'y ajoute rien.

Entre parenthèses, le nom de l'entité ou de l'option Home Assistant concernée.

## Prérequis

- Home Assistant `2024.12.0` ou plus récent.
- Des détecteurs de mouvement ou de présence placés dans une zone, et des lumières dans la même
  zone : l'interrupteur d'éclairage automatique et le réglage de luminosité n'existent que pour une
  zone équipée de lumières.
- Un capteur de luminosité dans la zone est conseillé : une zone sans capteur de luminosité ne
  dépend que du soleil pour être considérée comme sombre.

## Installer la beta

1. Dans HACS, ajoutez le dépôt personnalisé
   `https://github.com/Thank-you-Linus/Linus-Brain-public` (catégorie « Intégration »).
2. Ouvrez Linus Brain dans HACS, affichez les versions bêta du dépôt, choisissez la dernière version
   bêta et téléchargez-la.
3. Redémarrez Home Assistant, puis ajoutez l'intégration : **Paramètres → Appareils et services →
   Ajouter une intégration → Linus Brain**.
4. L'installation vous présente le Contrat de confiance, qui décrit les données envoyées au cloud
   Linus. Lisez-le, puis cochez « J'ai lu et j'accepte le Contrat de confiance » (`accept_contract`)
   si vous l'acceptez. Si vous ne l'acceptez pas, n'installez pas l'intégration.

## Activer l'éclairage d'une zone

1. Dans **Paramètres → Appareils et services → Linus Brain**, activez l'interrupteur « Lumière
   automatique - *zone* » (`feature_automatic_lighting`) de chaque zone à tester : il est désactivé
   par défaut.
2. Réglez « Luminosité de la lumière automatique - *zone* » (`turn_on_brightness`) : de 1 à 100 %,
   100 % par défaut.
3. Ouvrez les options de l'intégration (« Options Linus Brain ») pour régler le « Seuil de
   luminosité pour obscurité » (`dark_lux_threshold`, 20 lx par défaut) et l'option « Utiliser
   l'élévation solaire » (`use_sun_elevation`). L'entité « Seuil d'obscurité - *zone* »
   (`dark_threshold`) affiche le seuil appliqué.

## Quoi observer

Pendant la beta, regardez ce que fait chaque zone dont l'éclairage automatique est activé :

- **L'activité de la zone** : l'entité « Activité *zone* » (`activity`) passe par Vide, Inactif,
  Mouvement et Occupé, à partir de vos détecteurs de mouvement et de présence.
- **L'allumage dans le noir** : quand il fait sombre, le mouvement allume les lumières de la zone, à
  la luminosité que vous avez réglée.
- **L'extinction au départ** : les lumières s'éteignent quand la zone se vide.
- **La lumière éteinte à la main** : éteignez une lumière à la main : l'éclairage automatique ne la
  rallume pas tant que la zone n'est pas vide. L'entité d'activité indique si la zone est dans ce cas
  (attribut « manual_off_suspended »). Une ampoule dont l'interrupteur mural coupe le courant devient
  « indisponible » et ne compte pas.
- **Les diagnostics** : « État cloud » (`cloud_health`), « Dernière synchro » (`last_sync`) et
  « Erreurs » (`errors`) donnent l'état de la connexion au cloud, la date de la dernière
  synchronisation et les erreurs. Si le cloud Linus est injoignable, l'éclairage automatique continue
  de fonctionner et l'état cloud le signale.
- **La phase d'apprentissage** : tant qu'elle dure, Home Assistant affiche un rappel dans
  **Paramètres → Réparations**, avec sa date de fin.

## Signaler un problème

1. Signalez le problème dans les
   [tickets du dépôt public](https://github.com/Thank-you-Linus/Linus-Brain-public/issues) ou sur le
   [Discord de Linus](https://discord.com/invite/ej2Xn4GTww). Indiquez la version installée, la zone
   concernée, l'heure, ce que vous attendiez et ce qui s'est passé.
2. Ne publiez pas votre `instance_id` dans un ticket ni dans un salon public du Discord : il
   identifie durablement votre installation dans le cloud Linus. Si un mainteneur en a besoin, il
   vous le demandera ; envoyez-le seulement en message privé sur le Discord de Linus. Vous le
   trouvez dans **Paramètres → Appareils et services → Linus Brain → État cloud → Attributs**.
