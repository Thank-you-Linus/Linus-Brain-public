# Ce que Linus Brain vous apporte, et quand

*English version: [PROMISE.md](PROMISE.md)*

Ce document dit honnêtement ce que Linus Brain fait chez vous dès l'installation, ce qui demande
des semaines de données et ce qui n'existe pas encore. Il est distinct du
[Contrat de confiance](https://thankyou-linus.com/contrat-de-confiance-linus-brain/), qui décrit
les données envoyées au cloud Linus et que vous acceptez à l'installation : cette promesse ne le
modifie pas.

## La phase d'apprentissage

La phase d'apprentissage commence à l'acceptation du contrat de confiance et dure 28 jours.

Elle se termine avec le temps seul : 28 jours après la date d'acceptation enregistrée par
l'intégration. Tant qu'elle dure, Home Assistant affiche un rappel dans **Paramètres → Réparations**,
avec sa date de fin ; il disparaît de lui-même à la fin de la phase. Une installation antérieure au
contrat de confiance n'a pas de date d'acceptation : sa phase est considérée comme terminée et aucun
rappel n'apparaît.

Entre parenthèses, le nom de l'entité Home Assistant concernée.

## Disponible dès le jour 1

- **Activité par zone** (`activity`) : chaque zone passe par quatre niveaux d'activité (vide,
  inactive, mouvement, occupée), à partir de vos détecteurs de mouvement, de présence et de vos
  lecteurs multimédias.
- **Éclairage automatique** (`feature_automatic_lighting`) : allume les lumières d'une zone au
  mouvement quand il fait sombre, les éteint quand la zone se vide. **Désactivé par défaut** : un
  interrupteur par zone équipée de lumières, à activer zone par zone.
- **Seuil d'obscurité** (`dark_threshold`) : en dessous de cette luminosité, une zone équipée d'un
  capteur de luminosité est considérée comme sombre. Par défaut 20 lx ; vous pouvez le changer dans
  les options de l'intégration (« Seuil de luminosité pour obscurité »), et c'est votre valeur que
  l'éclairage automatique utilise. Tant qu'une lumière de la zone est allumée, la zone ne redevient
  claire qu'au-dessus de ce seuil + 130 lx (150 lx par défaut) ; entre les deux, elle reste dans son
  état, si bien que la lumière de vos lampes ne les fait pas s'éteindre et se rallumer en boucle.
  Toutes les lumières de la zone éteintes, le seuil seul décide (décidé le 9 novembre 2026).
  L'éclairage automatique attend 5 minutes avant d'éteindre les lumières parce que la zone est
  devenue claire, et ne les éteint que si la luminosité est alors encore au-dessus de cette limite ;
  sinon il attend 5 minutes de plus, et y renonce si la zone redevient sombre ou se vide. Un capteur
  qui ne dépasse jamais cette limite laisse les lumières allumées jusqu'à ce que la zone soit vide.
  Si une mesure qui suit cette extinction est sombre, même longtemps après, et que la zone ne s'est
  pas vidée entre-temps, c'est que vos lampes éclairaient le capteur : les lumières se rallument et
  restent allumées jusqu'à ce que la zone soit vide. Une mesure claire confirme l'extinction, mais
  seulement à partir de 2 minutes après : avant, vos lampes peuvent encore être en train de
  s'éteindre (décidé le 9 novembre 2026). Il en va de même une fois la zone dans l'activité
  occupée (après 5 minutes de mouvement par défaut) : quelqu'un qui reste dans la pièce ne garde
  pas les lumières allumées en plein jour (décidé le 22 décembre 2026). Avec l'option « Utiliser l'élévation solaire » (activée par défaut), une
  zone est aussi sombre quand le soleil est à moins de 3° au-dessus de l'horizon, quelle que soit la
  luminosité. Une zone sans capteur de luminosité ne dépend que du soleil : si l'option est
  désactivée, elle n'est jamais considérée comme sombre ; le soleil peut y allumer les lumières,
  jamais les éteindre : seule une zone vide les éteint. L'entité affiche le seuil appliqué : votre
  réglage, ou 20 lx. Ce n'est pas encore un seuil calculé pour votre maison. L'entité d'activité
  (`activity`) affiche les deux limites appliquées et si l'extinction par la luminosité est
  suspendue.
- **Diagnostics et synchro** (`last_sync`, `cloud_health`, `errors`, `monitored_areas`,
  `rule_engine`, `sync`) : date de la dernière synchronisation, état de la connexion au cloud,
  erreurs, zones surveillées, déclenchements des règles, et un bouton pour synchroniser maintenant.
- **Fonctionnement sans cloud** (`cloud_health`) : si le cloud Linus est injoignable, le suivi
  d'activité, l'éclairage automatique et les interrupteurs par zone continuent de fonctionner sur
  les données locales ; l'état de la connexion le signale, et tout reprend seul au retour du cloud.

## Après 4 semaines de données

Aujourd'hui, aucune fonction ne change après 4 semaines : Linus Brain fait au bout de la phase
d'apprentissage exactement ce qu'il fait le premier jour. Les données accumulées pendant cette
période serviront aux fonctions de la section suivante, quand elles existeront.

## Pas encore disponible

Ces fonctions ne sont **pas encore disponibles**. Elles ne sont pas promises pour une date donnée.

- **Seuils calculés pour votre foyer** : un seuil d'obscurité et une luminosité que Linus Brain
  calcule lui-même pour chacune de vos zones. Aujourd'hui, le seul seuil propre à votre installation
  est celui que vous réglez dans les options.
- **Règles déduites de vos habitudes** : des automatisations proposées à partir de ce que fait
  réellement votre maison.
- **Prise en compte de vos gestes manuels sur les lumières** : quand vous rallumez ou réglez une
  lumière à la main, Linus Brain n'en tient pas encore compte.
