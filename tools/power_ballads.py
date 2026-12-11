#!/usr/bin/env python3
"""
Revisa si la biblioteca tiene las 100 power ballads más reconocidas (10-12-2026), más las que agregó Niko.

La lista es un consenso de los rankings más citados: Ultimate Classic Rock (50 Greatest Power Ballads), Louder /
Classic Rock (40 Greatest Power Ballads), uDiscover Music (45 Best Power Ballads), completada con clásicos que se
repiten en VH1, Rolling Stone y similares. Para cada canción va el álbum del propio artista donde salió; si solo
salió como single de una banda sonora, el primer recopilatorio del artista que la incluye.

Uso (en el servidor, solo lee la base):
  python3 tools/power_ballads.py                 → las que faltan (artista / álbum / pista)
  python3 tools/power_ballads.py --todas         → además, dónde está cada una que sí tienes
  python3 tools/power_ballads.py --db RUTA       → otra base (por defecto music.db junto al repo)

Cuenta como encontrada si hay una pista con ese título (sin importar «Remastered», «Live», paréntesis…) y del
mismo artista (de la pista o del álbum). Si solo aparece en versión de otro artista, lo dice aparte.
"""
import argparse
import os
import re
import sqlite3
import sys
import unicodedata

# (artista, título, álbum original, año, [otros nombres del artista], [otros títulos])
BALADAS = [
    ("Prince", "Purple Rain", "Purple Rain", 1984, ["Prince and the Revolution", "Prince & The Revolution"], []),
    ("Heart", "Alone", "Bad Animals", 1987, [], []),
    ("Guns N' Roses", "November Rain", "Use Your Illusion I", 1991, [], []),
    ("Journey", "Don't Stop Believin'", "Escape", 1981, [], ["Dont Stop Believing"]),
    ("Foreigner", "I Want to Know What Love Is", "Agent Provocateur", 1984, [], []),
    ("Mötley Crüe", "Home Sweet Home", "Theatre of Pain", 1985, ["Motley Crue"], []),
    ("Aerosmith", "Dream On", "Aerosmith", 1973, [], []),
    ("Meat Loaf", "I'd Do Anything for Love (But I Won't Do That)", "Bat Out of Hell II: Back into Hell", 1993, [], []),
    ("Night Ranger", "Sister Christian", "Midnight Madness", 1983, [], []),
    ("Bryan Adams", "Heaven", "Reckless", 1984, [], []),
    ("REO Speedwagon", "Keep On Loving You", "Hi Infidelity", 1980, [], []),
    ("Journey", "Faithfully", "Frontiers", 1983, [], []),
    ("Mr. Mister", "Broken Wings", "Welcome to the Real World", 1985, ["Mr Mister"], []),
    ("Warrant", "Heaven", "Dirty Rotten Filthy Stinking Rich", 1989, [], []),
    ("Bonnie Tyler", "Total Eclipse of the Heart", "Faster Than the Speed of Night", 1983, [], []),
    ("Boston", "More Than a Feeling", "Boston", 1976, [], []),
    ("Journey", "Open Arms", "Escape", 1981, [], []),
    ("Phil Collins", "Against All Odds (Take a Look at Me Now)", "...Hits (single de 1984, de la banda sonora de la película)", 1998, [], []),
    ("Poison", "Every Rose Has Its Thorn", "Open Up and Say... Ahh!", 1988, [], []),
    ("Scorpions", "Wind of Change", "Crazy World", 1990, [], []),
    ("Ozzy Osbourne", "Mama, I'm Coming Home", "No More Tears", 1991, ["Ozzy"], []),
    ("Def Leppard", "Love Bites", "Hysteria", 1987, [], []),
    ("Cutting Crew", "(I Just) Died in Your Arms", "Broadcast", 1986, [], ["I Just Died in Your Arms Tonight"]),
    ("Roxette", "Listen to Your Heart", "Look Sharp!", 1988, [], []),
    ("Styx", "Lady", "Styx II", 1973, [], []),
    ("Bon Jovi", "Always", "Cross Road", 1994, [], []),
    ("Guns N' Roses", "Patience", "G N' R Lies", 1988, [], []),
    ("Berlin", "Take My Breath Away", "Count Three & Pray", 1986, [], []),
    ("Whitesnake", "Is This Love", "Whitesnake (1987)", 1987, [], []),
    ("Nazareth", "Love Hurts", "Hair of the Dog (edición de EE.UU.)", 1975, [], []),
    ("Genesis", "Throwing It All Away", "Invisible Touch", 1986, [], []),
    ("The Bangles", "Eternal Flame", "Everything", 1988, ["Bangles"], []),
    ("Kiss", "Beth", "Destroyer", 1976, [], []),
    ("Cheap Trick", "The Flame", "Lap of Luxury", 1988, [], []),
    ("Boston", "Amanda", "Third Stage", 1986, [], []),
    ("Air Supply", "All Out of Love", "Lost in Love", 1980, [], []),
    ("Lita Ford", "Close My Eyes Forever", "Lita", 1988, ["Lita Ford & Ozzy Osbourne", "Ozzy Osbourne"], []),
    ("Chicago", "You're the Inspiration", "Chicago 17", 1984, [], []),
    ("Bon Jovi", "I'll Be There for You", "New Jersey", 1988, [], []),
    ("Bad English", "Price of Love", "Bad English", 1989, [], []),
    ("Aerosmith", "I Don't Want to Miss a Thing", "O, Yeah! Ultimate Aerosmith Hits (single de 1998, de la banda sonora de Armageddon)", 2002, [], []),
    ("Starship", "Nothing's Gonna Stop Us Now", "No Protection", 1987, [], []),
    ("Skid Row", "I Remember You", "Skid Row", 1989, [], []),
    ("Motörhead", "I Ain't No Nice Guy", "March ör Die", 1992, ["Motorhead"], []),
    ("Cinderella", "Don't Know What You Got (Till It's Gone)", "Long Cold Winter", 1988, [], []),
    ("Asia", "The Smile Has Left Your Eyes", "Alpha", 1983, [], []),
    ("Pat Benatar", "Shadows of the Night", "Get Nervous", 1982, [], []),
    ("Jon Bon Jovi", "Blaze of Glory", "Blaze of Glory", 1990, ["Bon Jovi"], []),
    ("Tesla", "Love Song", "The Great Radio Controversy", 1989, [], []),
    ("Metallica", "Nothing Else Matters", "Metallica (Black Album)", 1991, [], []),
    ("Meat Loaf", "Two Out of Three Ain't Bad", "Bat Out of Hell", 1977, [], []),
    ("REO Speedwagon", "Can't Fight This Feeling", "Wheels Are Turnin'", 1984, [], []),
    ("Velvet Revolver", "Fall to Pieces", "Contraband", 2004, [], []),
    ("Bad English", "When I See You Smile", "Bad English", 1989, [], []),
    ("Peter Cetera", "Glory of Love", "Solitude/Solitaire", 1986, [], []),
    ("Kiss", "Reason to Live", "Crazy Nights", 1987, [], []),
    ("Cher", "I Found Someone", "Cher (1987)", 1987, [], []),
    ("Slaughter", "Fly to the Angels", "Stick It to Ya", 1990, [], []),
    ("Toto", "I Won't Hold You Back", "Toto IV", 1982, [], []),
    ("Europe", "Carrie", "The Final Countdown", 1986, [], []),
    ("Thunder", "Love Walked In", "Backstreet Symphony", 1990, [], []),
    ("Quarterflash", "Harden My Heart", "Quarterflash", 1981, [], []),
    ("The Darkness", "Love Is Only a Feeling", "Permission to Land", 2003, ["Darkness"], []),
    ("Alias", "More Than Words Can Say", "Alias", 1990, [], []),
    ("Winger", "Miles Away", "In the Heart of the Young", 1990, [], []),
    ("Queensrÿche", "Silent Lucidity", "Empire", 1990, ["Queensryche"], []),
    ("Eric Carmen", "All by Myself", "Eric Carmen", 1975, [], []),
    ("Badfinger", "Without You", "No Dice", 1970, [], []),
    ("Tina Turner", "We Don't Need Another Hero (Thunderdome)", "Simply the Best (single de 1985, de la banda sonora de Mad Max)", 1991, [], []),
    ("L.A. Guns", "The Ballad of Jayne", "Cocked & Loaded", 1989, ["LA Guns"], ["Ballad of Jayne"]),
    ("Ozzy Osbourne", "Goodbye to Romance", "Blizzard of Ozz", 1980, ["Ozzy"], []),
    ("Whitesnake", "Here I Go Again", "Whitesnake (1987)", 1987, [], ["Here I Go Again '87", "Here I Go Again 87"]),
    ("Bon Jovi", "Never Say Goodbye", "Slippery When Wet", 1986, [], []),
    ("The Cars", "Drive", "Heartbeat City", 1984, ["Cars"], []),
    ("Extreme", "More Than Words", "Extreme II: Pornograffitti", 1990, [], []),
    ("Mr. Big", "To Be with You", "Lean into It", 1991, ["Mr Big"], []),
    ("Bon Jovi", "Bed of Roses", "Keep the Faith", 1992, [], []),
    ("Guns N' Roses", "Don't Cry", "Use Your Illusion I", 1991, [], ["Don't Cry (Original)"]),
    ("Firehouse", "Love of a Lifetime", "Firehouse", 1990, ["FireHouse"], []),
    ("White Lion", "When the Children Cry", "Pride", 1987, [], []),
    ("Damn Yankees", "High Enough", "Damn Yankees", 1990, [], []),
    ("Def Leppard", "Bringin' On the Heartbreak", "High 'n' Dry", 1981, [], ["Bringing On the Heartbreak"]),
    ("Heart", "What About Love", "Heart (1985)", 1985, [], []),
    ("Aerosmith", "Angel", "Permanent Vacation", 1987, [], []),
    ("Aerosmith", "Cryin'", "Get a Grip", 1993, [], ["Crying"]),
    ("Scorpions", "Still Loving You", "Love at First Sting", 1984, [], []),
    ("Kiss", "Forever", "Hot in the Shade", 1989, [], []),
    ("Great White", "Save Your Love", "Once Bitten", 1987, [], []),
    ("Survivor", "The Search Is Over", "Vital Signs", 1984, [], []),
    ("Foreigner", "Waiting for a Girl Like You", "4", 1981, [], []),
    ("Chicago", "Hard to Say I'm Sorry", "Chicago 16", 1982, [], ["Hard to Say I'm Sorry / Get Away"]),
    ("Poison", "Something to Believe In", "Flesh & Blood", 1990, [], []),
    ("Winger", "Headed for a Heartbreak", "Winger", 1988, [], []),
    ("Bryan Adams", "(Everything I Do) I Do It for You", "Waking Up the Neighbours", 1991, [], []),
    ("Queen", "Who Wants to Live Forever", "A Kind of Magic", 1986, [], []),
    ("Skid Row", "18 and Life", "Skid Row", 1989, [], []),
    ("Mötley Crüe", "Without You", "Dr. Feelgood", 1989, ["Motley Crue"], []),
    ("Cinderella", "Nobody's Fool", "Night Songs", 1986, [], []),
    ("Steelheart", "I'll Never Let You Go", "Steelheart", 1990, [], ["I'll Never Let You Go (Angel Eyes)"]),
    ("Dokken", "Alone Again", "Tooth and Nail", 1984, [], []),
    # Agregadas por Niko (11-12-2026)
    ("Player", "Baby Come Back", "Player", 1977, [], []),
    ("Tina Turner", "The Best", "Foreign Affair", 1989, [], ["Simply the Best"]),
    ("U2", "One", "Achtung Baby", 1991, [], []),
    ("Eagles", "Hotel California", "Hotel California", 1976, ["The Eagles"], []),
    ("Crowded House", "Don't Dream It's Over", "Crowded House", 1986, [], []),
    ("Derek and the Dominos", "Layla", "Layla and Other Assorted Love Songs", 1970, ["Eric Clapton", "Derek & The Dominos"], []),
    ("Led Zeppelin", "Stairway to Heaven", "Led Zeppelin IV", 1971, [], []),
    ("Dire Straits", "Sultans of Swing", "Dire Straits", 1978, [], []),
    ("The Outfield", "Your Love", "Play Deep", 1985, ["Outfield"], []),
    # Segunda vuelta (11-12-2026): piezas fundamentales de artistas de la lista, grandes que faltaban y one hit wonders
    ("Foreigner", "I Don't Want to Live Without You", "Inside Information", 1987, [], []),
    ("Scorpions", "Send Me an Angel", "Crazy World", 1990, [], []),
    ("Scorpions", "Holiday", "Lovedrive", 1979, [], []),
    ("Scorpions", "Always Somewhere", "Lovedrive", 1979, [], []),
    ("Scorpions", "When the Smoke Is Going Down", "Blackout", 1982, [], []),
    ("Cheap Trick", "Ghost Town", "Lap of Luxury", 1988, [], []),
    ("Cheap Trick", "Tonight It's You", "Standing on the Edge", 1985, [], []),
    ("Heart", "These Dreams", "Heart (1985)", 1985, [], []),
    ("Heart", "All I Wanna Do Is Make Love to You", "Brigade", 1990, [], []),
    ("Journey", "Who's Crying Now", "Escape", 1981, [], []),
    ("Journey", "Send Her My Love", "Frontiers", 1983, [], []),
    ("Journey", "Lights", "Infinity", 1978, [], []),
    ("Journey", "When You Love a Woman", "Trial by Fire", 1996, [], []),
    ("Steve Perry", "Foolish Heart", "Street Talk", 1984, [], []),
    ("REO Speedwagon", "Time for Me to Fly", "You Can Tune a Piano, but You Can't Tuna Fish", 1978, [], []),
    ("Bon Jovi", "Wanted Dead or Alive", "Slippery When Wet", 1986, [], []),
    ("Bon Jovi", "This Ain't a Love Song", "These Days", 1995, [], []),
    ("Def Leppard", "Have You Ever Needed Someone So Bad", "Adrenalize", 1992, [], []),
    ("Def Leppard", "Two Steps Behind", "Retro Active", 1993, [], []),
    ("Aerosmith", "Amazing", "Get a Grip", 1993, [], []),
    ("Whitesnake", "The Deeper the Love", "Slip of the Tongue", 1989, [], []),
    ("Poison", "I Won't Forget You", "Look What the Cat Dragged In", 1986, [], []),
    ("Warrant", "I Saw Red", "Cherry Pie", 1990, [], []),
    ("Firehouse", "When I Look Into Your Eyes", "Hold Your Fire", 1992, ["FireHouse"], []),
    ("Bryan Adams", "Please Forgive Me", "So Far So Good", 1993, [], []),
    ("Chicago", "If You Leave Me Now", "Chicago X", 1976, [], []),
    ("Chicago", "Hard Habit to Break", "Chicago 17", 1984, [], []),
    ("Styx", "Babe", "Cornerstone", 1979, [], []),
    ("Pat Benatar", "We Belong", "Tropico", 1984, [], []),
    ("Survivor", "I Can't Hold Back", "Vital Signs", 1984, [], []),
    ("Toto", "I'll Be Over You", "Fahrenheit", 1986, [], []),
    ("Roxette", "It Must Have Been Love", "Don't Bore Us, Get to the Chorus! (single de 1990, de Pretty Woman)", 1995, [], []),
    ("Richard Marx", "Right Here Waiting", "Repeat Offender", 1989, [], []),
    ("Gary Moore", "Still Got the Blues (For You)", "Still Got the Blues", 1990, [], ["Still Got the Blues"]),
    ("Benny Mardones", "Into the Night", "Never Run, Never Hide", 1980, [], []),
    ("Sheriff", "When I'm with You", "Sheriff", 1983, [], []),
    ("Glass Tiger", "Don't Forget Me (When I'm Gone)", "The Thin Red Line", 1986, [], []),
    ("Honeymoon Suite", "What Does It Take", "The Big Prize", 1986, [], []),
    ("John Waite", "Missing You", "No Brakes", 1984, [], []),
    ("The Jeff Healey Band", "Angel Eyes", "See the Light", 1988, ["Jeff Healey"], []),
    ("Giant", "I'll See You in My Dreams", "Last of the Runaways", 1989, [], []),
    ("Kansas", "Dust in the Wind", "Point of Know Return", 1977, [], []),
    ("Lynyrd Skynyrd", "Free Bird", "(Pronounced 'Lĕh-'nérd 'Skin-'nérd)", 1973, [], ["Freebird"]),
]


def norm(s):
    """minúsculas, sin tildes, sin puntuación, & → and, sin «the» inicial."""
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    s = s.replace('&', ' and ').replace("'", '').replace('’', '')
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    return re.sub(r'^the ', '', s)


def titulo_base(s):
    """Quita paréntesis/corchetes y colas « - Remastered 2011», « - Live»…"""
    s = re.sub(r'[\(\[][^\)\]]*[\)\]]', ' ', s or '')
    s = re.split(r'\s+[-–—/]\s+', s)[0]
    return norm(s)


def variantes_titulo(titulo, otros):
    vs = {titulo_base(titulo), norm(titulo)}
    for o in otros:
        vs |= {titulo_base(o), norm(o)}
    return {v for v in vs if v}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--db', default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'music.db'))
    ap.add_argument('--todas', action='store_true', help='mostrar también dónde está cada una que sí tienes')
    a = ap.parse_args()
    if not os.path.isfile(a.db):
        sys.exit(f'No encuentro la base: {a.db}')
    con = sqlite3.connect(f'file:{a.db}?mode=ro', uri=True)
    filas = con.execute('''SELECT t.title, t.artist, t.album_artist, ar.name, al.name
                           FROM tracks t LEFT JOIN albums al ON al.id = t.album_id
                           LEFT JOIN artists ar ON ar.id = al.artist_id''').fetchall()
    por_titulo = {}
    for titulo, art_pista, art_album, art_carpeta, album in filas:
        for clave in {titulo_base(titulo), norm(titulo)}:
            if clave:
                por_titulo.setdefault(clave, []).append(
                    (' / '.join(x for x in {art_pista, art_album, art_carpeta} if x), album or '?'))

    faltan, tienes, versiones = [], [], []
    for artista, titulo, album, anio, alias, otros in BALADAS:
        nombres = [norm(n) for n in [artista] + alias]
        candidatos = []
        for v in variantes_titulo(titulo, otros):
            candidatos += por_titulo.get(v, [])
        propios = [c for c in candidatos if any(n and f' {n} ' in f' {norm(c[0])} ' for n in nombres)]
        if propios:
            tienes.append((artista, titulo, sorted({c[1] for c in propios})))
        else:
            faltan.append((artista, album, anio, titulo))
            if candidatos:
                versiones.append((artista, titulo, sorted({f'{c[0]} — {c[1]}' for c in candidatos})[:3]))

    total = len(BALADAS)
    print(f'Power ballads: tienes {len(tienes)} de {total}; faltan {len(faltan)}.\n')
    if faltan:
        print('FALTAN (artista / álbum original / pista):')
        for i, (artista, album, anio, titulo) in enumerate(faltan, 1):
            print(f'{i:>3}. {artista} / {album} ({anio}) / {titulo}')
    if versiones:
        print('\nDe esas, las tienes solo en versión de otro artista (o con el artista escrito distinto):')
        for artista, titulo, donde in versiones:
            print(f'   · {artista} — {titulo}: ' + ' | '.join(donde))
    if a.todas and tienes:
        print('\nLAS QUE TIENES:')
        for artista, titulo, albumes in tienes:
            print(f'   ✓ {artista} — {titulo}: ' + ' | '.join(albumes[:3]))


if __name__ == '__main__':
    main()
