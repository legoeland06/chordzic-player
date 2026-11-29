# chordZIC — player web (:8090)

Interface de lecture des projets chordZIC, servie sur le port 8090.

- `server.py` — serveur HTTP (stdlib), proxifie `/render-wav` vers le moteur
  chordZIC (`:4000`) et sert l'interface.
- `index.html` — interface du player.
- Données servies : `~/ChordZIC/grilles/`.
- Unité systemd utilisateur : `chordzic-player.service`
  (`WorkingDirectory` = ce dossier, `Restart=always`).

Lancement manuel :

```bash
python3 server.py --port 8090
```
