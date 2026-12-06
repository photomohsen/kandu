# Making a theme

A theme gives every role and thing the dashboard and the messages name its word, and the dashboard its colours, logo, icons and overview picture. It never changes what Kandu does (DESIGN §7). This guide makes an install's own theme without code.

## 1. Copy a shipped theme

Shipped themes live in `kandu/themes/`. Copy one into the install's private themes folder, `local/themes/`, under a new name of lowercase letters, digits and dashes that no shipped theme uses:

```sh
mkdir -p local/themes
cp -r kandu/themes/hive local/themes/my-theme
```

`local/` is the install's private config and never goes into the repo, so a customer's words stay out of the public code.

## 2. Change what you want

The folder holds:

- `theme.json`: the theme's own name in each language (`names`) and its colours (`colors`, with a `light` and a `dark` set of CSS custom properties). Both colour sets must be there.
- `vocabulary/<code>.json`: the word for each of Kandu's roles and things in that language, such as `"queen": "foreman"`. Keep every key; change only the words. A word you leave out is Hive's.
- `overview.js` and `overview.css`: the overview picture and the icons. Leave them out to use Hive's.
- `logo.svg`: the page's icon. Leave it out to use Hive's.

Every file must be UTF-8 JSON (or SVG, JS and CSS), and each vocabulary file a JSON object of words.

## 3. Check it and choose it

```sh
.venv/bin/python -m kandu.doctor
```

The doctor warns when the chosen theme is missing or broken. In the dashboard's settings tab, under **Theme and language**, the new theme is offered by its own name. A broken one is not offered: the tab names it and the file at fault, such as `vocabulary/fa.json`, and the install keeps its theme. Choose it, and each open page shows it on its next refresh. The choice is written to `kandu.yaml` as `dashboard.theme`.

If `kandu.yaml` names a theme that is no longer there, Kandu shows Hive and the doctor warns.
