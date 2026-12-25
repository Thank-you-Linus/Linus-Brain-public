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
- **Lumière éteinte à la main respectée** (`activity`) : quand une lumière d'une zone qui n'est pas
  vide est éteinte par autre chose que Linus Brain (interrupteur ou télécommande connectés, application
  du fabricant, Linus Dashboard, assistant vocal, une de vos automatisations), l'éclairage automatique
  de la zone ne rallume plus ses lumières, ne les baisse plus et ne les éteint plus pour la luminosité,
  jusqu'à ce que la zone soit vide. Une ampoule dont l'interrupteur mural coupe le courant devient
  « indisponible » : elle ne compte pas. Une lumière éteinte par Linus Brain lui-même ne compte pas,
  sauf si elle signale son extinction plus de 5 secondes après la commande (certaines lumières
  lentes) : elle compte alors comme éteinte à la main. L'entité d'activité indique si la zone est dans
  ce cas (attribut « manual_off_suspended »).
- **Luminosité d'allumage par zone** (`turn_on_brightness`) : un réglage par zone équipée de
  lumières, de 1 à 100 % (100 % par défaut), gardé après un redémarrage. Chaque allumage automatique
  des lumières de la zone se fait à cette valeur. Les lumières déjà allumées gardent leur luminosité,
  sauf au retour de l'activité inactive (dont la baisse vient de Linus Brain) : toutes les lumières
  allumées de la zone repassent alors à cette valeur. Votre réglage l'emporte toujours. Sans
  réglage, et à partir de 5 réglages manuels de luminosité d'une lumière déjà allumée de la zone,
  faits depuis Home Assistant par un utilisateur connecté, la valeur appliquée est la médiane de ses
  20 derniers réglages, un réglage très éloigné des autres étant écarté ; d'ici là, 100 %. Seulement
  avec le contrat de confiance accepté : vos réglages partent au cloud Linus, qui calcule cette
  luminosité ; sans cloud, la dernière luminosité apprise reste appliquée. Une zone qui existait
  avant cette version garde sa valeur comme si vous l'aviez réglée ; le service *Use learned
  turn-on brightness* rend la main à la valeur apprise. L'entité affiche la luminosité appliquée et
  sa source (réglée, apprise, par défaut).
- **Seuil d'obscurité** (`dark_threshold`) : en dessous de cette luminosité, une zone équipée d'un
  capteur de luminosité est considérée comme sombre. Par défaut 20 lx ; vous pouvez le changer dans
  les options de l'intégration (« Seuil de luminosité pour obscurité »), et c'est votre valeur que
  l'éclairage automatique utilise. Tant qu'une lumière de la zone est allumée, la zone ne redevient
  claire qu'au-dessus de ce seuil + une marge (130 lx par défaut, soit 150 lx, ou la marge apprise
  pour la zone, voir plus bas) ; entre les deux, elle reste dans son état, si bien que la lumière de vos lampes ne les fait pas s'éteindre et se rallumer en boucle.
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
  **Marge apprise par zone** : quand Linus Brain allume lui-même les lumières d'une zone, toutes ses lumières
  éteintes et la lumière naturelle stable (à 15 lx près pendant 2 minutes), il mesure de combien la
  luminosité a monté 2 minutes plus tard ; tout autre allumage ou extinction d'une lumière de la zone
  pendant ce temps annule la mesure (pas un changement de luminosité ou de couleur d'une lumière
  déjà allumée, ni une lumière qui sort d'« indisponible » ou y passe, comme une ampoule sur
  interrupteur mural). Un allumage fait par quelqu'un d'autre n'est jamais mesuré, et une hausse
  de luminosité seule ne compte jamais comme un allumage (décidé le 23 décembre 2026). À partir de
  5 allumages de ce type, la marge de la zone devient 1,25 × la médiane de ses 20 dernières hausses,
  arrondie au dixième de lux supérieur ; d'ici là, et dans une zone sans capteur de luminosité, la
  marge reste celle de l'app d'éclairage, 130 lx sans réglage. Cette marge est calculée sur place par
  Linus Brain : les hausses restent dans votre Home Assistant, rien ne part au cloud pour elle,
  contrat de confiance accepté ou non. L'entité d'activité affiche la marge appliquée et si elle est
  apprise ou celle par défaut.
- **Réglages à la main envoyés au cloud** (`cloud_health`) : un changement de luminosité ou de
  couleur d'une lumière déjà allumée (luminosité, température de couleur, couleur), fait à la main
  sur une lumière d'une zone, part au cloud Linus avec vos autres gestes manuels sur les lumières,
  seulement si le contrat de confiance est accepté. Un curseur que vous faites glisser part comme un
  seul réglage, sa valeur finale, 3 secondes après le dernier mouvement. Les changements faits par
  Linus Brain ou par une de vos automatisations ne partent pas. Un réglage que le cloud n'a pas reçu
  attend son retour ; l'état de la connexion compte ceux en attente.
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

- **Seuil d'obscurité calculé pour votre foyer** : un seuil d'obscurité que Linus Brain calcule
  lui-même pour chacune de vos zones. Aujourd'hui, le seul seuil d'obscurité propre à votre
  installation est celui que vous réglez dans les options (la marge de luminosité, elle, est apprise
  par zone, voir plus haut).
- **Règles déduites de vos habitudes** : des automatisations proposées à partir de ce que fait
  réellement votre maison.
- **Règles apprises de vos gestes manuels** : Linus Brain ne tire encore aucune règle de ce que vous
  faites à la main sur vos lumières. Vos réglages de luminosité et de couleur partent désormais au
  cloud (voir plus haut) ; l'extinction à la main suspend l'éclairage automatique de la zone, et vos
  réglages de luminosité servent à la luminosité d'allumage (voir plus haut). Chaque geste manuel
  envoyé au cloud indique s'il défait une action de Linus Brain faite dans la même zone au plus
  10 minutes plus tôt : c'est ce qui permettra à Linus d'apprendre de vos corrections.
