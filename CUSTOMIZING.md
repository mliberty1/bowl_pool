# Customizing the look of the Bowl Pool

The site has one standard look (tagged `1.0` in git) and can wear a **skin** on
top of it. A skin is a small file that changes how the site looks without
changing how it works. The admin picks which skin everyone sees, or sets the
site to rotate through several, one per day.

You do not need to write any code to take part. Describe what you would like
("warmer colours", "bigger team names", "make the leader stand out more") and
send it to the pool admin, who can turn it into a skin. The rest of this page
says what is easy to change, what is harder, and how a skin is built.

## What you can change

### Easy: colours, fonts, spacing

These are single named values. Changing one changes it everywhere it is used,
on every page, on phones and on desktop.

| What | Examples |
| --- | --- |
| Page and panel backgrounds | dark, light, tinted |
| The bar across the top | its colour (also used for your selected pick) |
| Highlight colour | the leader's total, main buttons, the underline on the current tab |
| Win, loss and push colours | the green, red and yellow of finished picks |
| Colours for rare and one-of-a-kind picks | the tint on picks that only one or two people made |
| Text colours | main text, quieter secondary text, links |
| Lines and borders | colour and strength of table lines |
| Fonts | the main font and the font used for numbers |
| Corner rounding and shadows | square or rounded panels, flat or raised |

### Moderate: how individual pieces are drawn

A skin can also restyle specific pieces, for example:

- the size or weight of team names, scores and totals
- how the leader is marked (glow, colour, a border)
- the "Final" and "Live" badges
- how a selected pick looks on My Picks
- hiding something you find distracting, such as the bowl name line

### Harder: page layout

A skin can supply its own version of a whole page (for example a different
scoreboard arrangement). This is real work and needs testing on a phone in
both orientations and in print, because that is where layouts break.

### Not changeable by a skin

- How scoring works, who can see picks and when, and when picks lock.
- How the scoreboard scrolls on phones (the page scrolls up and down, the
  table scrolls sideways, and the names and games stay pinned). This was
  tuned so that phone browsers hide their own toolbars; skins should leave
  it alone.
- Printing always uses light, paper-friendly colours.

## Trying a skin

Add `?skin=<name>` to any page address, for example
`/scoreboard?skin=daylight`. Only you see it, and it stays on as you move
around the site. A note at the top of the page reminds you, with a link to
stop. `?skin=default` also stops the preview.

Two sample skins are included:

- `daylight`: a light look for bright rooms
- `holiday`: evergreen with a deep red bar and gold highlights

## For the admin: choosing the skin

Admin → **Site Skin** lets you:

- use one look for everyone (Standard, or any installed skin), or
- rotate daily through two or more looks. The look changes at midnight US
  Eastern time, and the page shows the next seven days.

Switching takes effect immediately and needs no deploy. Adding a new skin
does need a deploy, because a skin is a file in the repository.

## Making a skin

1. Create a branch.
2. Add `static/skins/<name>.css`. The name is lowercase letters, digits and
   hyphens. Start the file with a comment; the text before the colon is the
   title shown on the admin page:

   ```css
   /* Sunset: warm oranges on a dark plum background */
   @media screen {
     :root {
       --bg: #1b1020;
       --surface: #261730;
       --brand: #7a2e12;
       --accent: #fb923c;
       --leader: #fb923c;
     }
   }
   ```

   Keep everything inside `@media screen { ... }` so printing is unaffected.
   Set only the values you want to change; the rest come from the standard
   theme.
3. Preview it with `?skin=<name>` on a local copy (see DEVELOPMENT.md), or
   merge it and preview it on the live site. Merging a skin changes nothing
   for anyone until the admin selects it.
4. Check the scoreboard and My Picks on a phone, portrait and landscape.

### The values a skin can set

All of these are defined at the top of `static/theme.css`.

| Value | Used for |
| --- | --- |
| `--font`, `--font-num` | main font; font for scores and totals |
| `--bg` | page background |
| `--surface`, `--surface-2` | panels and table cells; inputs and alternate rows |
| `--text`, `--muted` | main text; secondary text |
| `--border`, `--border-soft`, `--hairline` | panel and table lines; lighter cell lines; the line above the points in a pick |
| `--radius`, `--radius-sm`, `--shadow` | corner rounding; panel shadow |
| `--brand`, `--brand-hover`, `--brand-edge`, `--on-brand` | top bar and selected pick; hover shade; outline of a selected pick; text on the bar |
| `--accent`, `--on-accent` | main buttons and the current-tab underline; text on them |
| `--link` | links |
| `--th-bg`, `--th-text`, `--total-bg` | scoreboard name row; its text; totals row |
| `--leader` | the leader's total |
| `--win-bg`, `--win-text` | winning picks |
| `--loss-bg`, `--loss-text` | losing picks |
| `--push-bg`, `--push-text` | pushes, and warning boxes |
| `--rare-bg`, `--rare-text` | a pick only two people made |
| `--unique-bg`, `--unique-text` | a pick only one person made |
| `--info-bg`, `--info-text` | information boxes |
| `--live`, `--danger` | the Live badge; delete and clear buttons |
| `--field-grass`, `--field-stripe`, `--field-scrimmage`, `--field-first` | the pop-up field view of a live game: grass, darker stripes, the ball's line, the first-down line (set these on `.field-dialog`) |

A light skin should also set `color-scheme: light;` so form controls match.

### Restyling a piece

Below the values, a skin can add ordinary CSS rules for the pieces named in
`static/theme.css` (for example `.p-total` for the totals under each name,
`.team-name`, `.run-total`, `.badge-live`, `.team-pick.selected`). Keep
these inside `@media screen` too.

### Replacing a page

Put a replacement in `templates/skins/<name>/` with the same file name as the
standard page, for example `templates/skins/sunset/scoreboard.html`. It is
used whenever that skin is active; any page the skin does not supply uses the
standard one. Start from a copy of the standard page, and keep the element ids
and the script at the bottom of the scoreboard, which the live refresh and the
pinned name row rely on.

## Going back

Selecting **Standard** on the Site Skin page returns everyone to the standard
look. The `1.0` tag in git marks the site as it was before skins were added.
