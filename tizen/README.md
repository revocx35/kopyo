# Kopyo on a Samsung TV

For TVs from 2022 on (Tizen 6.5 or newer). The app on the TV is small: it finds your server and opens `/tv`, the television version of Kopyo's page. A new version of Kopyo reaches the TV by itself. Install the app again only when this folder changes.

## What the server needs

An `https` address with a certificate the TV trusts, such as one from Let's Encrypt. The TV refuses Kopyo's own self-made certificate and offers no way to accept it. If your address sits behind another sign-in (Authentik, Authelia), give the TV one without it that only your home network can open. Kopyo still asks for its own password.

## Install

1. On the TV: Apps, type `12345` on the remote, switch Developer mode on, enter the address of your computer, and restart the TV.
2. Build the package: `python3 tizen/build.py --server https://kopyo.example.com`
3. Sign and install `tizen/dist/Kopyo.wgt`. Samsung accepts only packages signed for your own TV, with a free Samsung account. [Apps2Samsung](https://github.com/Apps2Samsung/Apps2Samsung) does both steps in one, Tizen Studio works too.

Keep the certificate: an update must be signed with the same one, or the app has to be removed first.

## The remote control

| Key | Browsing | Watching |
|---|---|---|
| Arrows | move | left and right: 10 seconds, up and down: the controls |
| OK | open | pause, or press the chosen button |
| Back | one step back | hide the controls, then leave |
| Play/Pause | play the chosen title, never download it | pause |

Admin settings are not on the TV. Use the page on a computer or phone.
