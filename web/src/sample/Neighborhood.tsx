import { memo } from 'react'

// All geometry is illustrative. Only the fixture's discrete fixes select positions.
const street =
  'M120 262 H208 Q241 262 256 229 L267 204 Q282 171 316 171 H452 Q483 171 497 142 L507 122 Q521 94 552 94 H642'
const symbols = (
  <defs>
    <g id="tree">
      <ellipse cy="9" rx="12" ry="6" fill="#849560" opacity=".22" />
      <path d="M0 -4v14" stroke="#776441" strokeWidth="3" />
      <path
        d="M-10 -4Q-9 -19 0 -19T10 -4Q11 5 0 5T-10 -4"
        fill="#85aa75"
        stroke="#618c61"
        strokeWidth="1.3"
      />
      <path
        d="M0 -15Q-7 -9 -5 -3"
        fill="none"
        stroke="#b8d398"
        strokeWidth="3"
        strokeLinecap="round"
      />
    </g>
    <g id="bush">
      <ellipse cy="4" rx="13" ry="5" fill="#6b914c" opacity=".22" />
      <circle cx="-6" cy="-2" r="6" fill="#a9c489" />
      <circle cy="-8" r="3" fill="#c5d69b" />
      <circle cx="3" cy="-4" r="8" fill="#86a86d" />
    </g>
    <g id="house" stroke="#614e3d" strokeWidth="2.4" strokeLinejoin="round">
      <ellipse cy="1" rx="53" ry="9" fill="#7a6746" stroke="none" opacity=".2" />
      <path d="M-36 0V-44L-7-66L34-44V0Z" fill="#fff2cd" />
      <path d="M-6-54L34-44V0H15V-42Z" stroke="none" fill="#edd6a9" />
      <path d="M13-52V-72H25V-47" fill="#d4875d" />
      <path d="M-46-39L-9-71H9L45-39H12L-10-57L-34-36Z" fill="#d86d49" />
      <path d="M-43-39L-10-67L22-39" fill="none" stroke="#f6af79" strokeWidth="3" />
      <path d="M-19 0V-21Q-19-30-10-30T-1-21V0" fill="#37735a" />
      <circle cx="-6" cy="-13" r="1.8" stroke="none" fill="#ffd085" />
      <path d="M10-28H26V-12H10Z" fill="#a8d3d0" />
      <path d="M18-28V-12M10-20H26" strokeWidth="1.7" />
      <path d="M-26 0H5V4H-26Z" fill="#f4d5ac" />
      <circle cx="-10" cy="-44" r="4" fill="#c3e3dc" />
      <use href="#bush" x="33" y="-3" stroke="none" />
      <use href="#bush" x="-37" y="-3" stroke="none" />
    </g>
    <g id="shop" stroke="#644638" strokeWidth="2.5" strokeLinejoin="round">
      <ellipse cy="1" rx="61" ry="9" fill="#795535" stroke="none" opacity=".19" />
      <path d="M-42 0V-70H42V0Z" fill="#ffdfa8" />
      <path d="M-46-72H46V-64H-46Z" fill="#bf523a" />
      <path d="M-33-34H-10V0H-33Z" fill="#2c6657" />
      <path d="M-27-28H-16V-16H-27ZM-1-34H33V-10H-1Z" fill="#b9dbd1" />
      <path d="M15-34V-10M-5-9H36" strokeWidth="3" />
      <path d="M4-16L12-26M22-16L28-24" stroke="#edffef" strokeWidth="3" strokeLinecap="round" />
      <path d="M-42-60H42L50-43H-50Z" fill="#fff6da" />
      {Array.from({ length: 9 }, (_, i) => (
        <g key={i} fill={i % 2 ? '#fff5de' : '#e05237'}>
          <path
            d={'M' + (-42 + 9.33 * i) + '-59h9.34L' + (-50 + 11.11 * (i + 1)) + '-43h-11.11Z'}
            stroke="none"
          />
          <path
            d={'M' + (-50 + 11.11 * i) + '-43v3a5.56 5.56 0 0 0 11.12 0v-3Z'}
            strokeWidth="1.5"
          />
        </g>
      ))}
      <path d="M-52-11H-36L-39 0H-49ZM37-12H52L50 0H40Z" fill="#d2794e" />
      <use href="#bush" x="-44" y="-14" stroke="none" />
      <use href="#bush" x="45" y="-16" stroke="none" />
      <circle cy="-70" r="17" fill="#fffdf5" />
      <image href="/tomato.svg" x="-14" y="-84" width="28" height="28" />
    </g>
    <g id="scooter" stroke="#263e36" strokeWidth="3" strokeLinejoin="round" strokeLinecap="round">
      <ellipse cy="2" rx="54" ry="7" stroke="none" fill="#654832" opacity=".23" />
      <path d="M-66-26H-55M-77-37H-58M-63-48H-51" fill="none" stroke="#9e5842" strokeWidth="3" />
      {[-29, 32].map((x) => (
        <g key={x}>
          <circle cx={x} cy="-10" r="12" fill="#22332e" />
          <circle cx={x} cy="-10" r="6" fill="#faf4dd" stroke="#a4b0a6" />
        </g>
      ))}
      <path
        fill="#ea4631"
        d="M-48-12Q-48-32-29-34H-4L4-20H15L22-42L17-53H26L38-22Q18-25 18-9H-9L-14-14H-43Z"
      />
      <path d="M15-15Q28-36 48-19L48-14Q30-22 20-8Z" fill="#f35b3f" />
      <path d="M-40-20Q-34-29-19-24" fill="none" stroke="#ffb09a" />
      <path d="M17-54H34V-43H22Z" fill="#ffe09b" />
      <path d="M-34-41H-3Q2-41 2-36V-32H-34Z" fill="#543930" />
      <rect x="-52" y="-66" width="32" height="32" rx="5" fill="#cf3124" />
      <path d="M-51-58H-20" strokeWidth="2" />
      <path d="M-39-50H-32V-44H-39Z" fill="#fff8e6" stroke="#fff8e6" />
      <path d="M-13-47L11-42L7-26L13-23V-20H-1V-34L-17-37Z" fill="#243e39" />
      <path d="M-19-45Q-19-62-8-69L2-67L5-48Z" fill="#226547" />
      <path d="M-8-61L4-51L20-53" strokeWidth="9" fill="none" />
      <path d="M-8-61L4-51L19-53" fill="none" stroke="#419464" strokeWidth="4.5" />
      <circle cx="20" cy="-53" r="3.7" fill="#ffc58d" strokeWidth="2" />
      <path d="M-7-72L-6-66Q11-60 12-70L15-71L11-80H-6Z" fill="#ffc38e" />
      <path d="M-13-69Q-21-91-4-94Q11-96 14-81H1L-3-70Z" fill="#ec4432" />
      <path d="M-9-85Q-6-90 1-89" stroke="#ffb29b" fill="none" />
      <path d="M1-81H17" strokeWidth="4" />
    </g>
  </defs>
)

const scenery = (
  <g>
    <rect width="760" height="380" fill="#eee6d5" />
    <g fill="#e5d9c3" opacity=".65">
      {Array.from({ length: 6 }, (_, j) =>
        Array.from({ length: 10 }, (_, i) => (
          <rect
            key={j * 10 + i}
            x={i * 87 - 48 + (j % 2) * 24}
            y={j * 72 - 34}
            width={i % 2 ? 68 : 54}
            height={j % 3 ? 49 : 54}
            rx="6"
          />
        )),
      )}
    </g>
    <path
      d="M-10 18L191 84Q212 93 198 126L165 183H-10ZM336 381L380 269Q391 239 425 239H523L583 390Z M600-12H765V186L717 172L591 29Z"
      fill="#d4dfba"
    />
    <g stroke="#faf6e9" strokeWidth="12" fill="none" strokeLinejoin="round">
      <path d="M50-20L-23 180M121-20L-36 326M273-27L126 382M374-10L187 397M505-30L443 121L390 244L319 420M561 162L651 398M707 141L770 298M338 48H823M206 132H485M279 231H573M-45 323H402M544 296L767 194M236 193L-2 117M278 25L440 96M595 11L596 143M-10 373L169 374" />
      <path
        d="M0 4L263 98Q289 106 309 68L358-33M-32 58L230 149M229 390L553 388M-51 270L287 367M370-22L412 107H700L789 142M506 206L514 377"
        strokeWidth="7"
      />
    </g>
    <path d="M802 286Q711 236 653 291T492 403" fill="none" stroke="#fdf8e7" strokeWidth="71" />
    <path d="M802 286Q711 236 653 291T492 403" fill="none" stroke="#a4cecd" strokeWidth="58" />
    <path
      d="M779 267Q708 242 646 302M630 332Q575 383 517 388"
      fill="none"
      stroke="#cce6df"
      strokeWidth="3"
      strokeDasharray="26 14"
      strokeLinecap="round"
    />
    <path
      d="M128 393L206 219L307 -11M376 396L438 258Q456 214 521 216L598 214L791 122M28-24L-32 92M459-15L509 18Q555 51 572 96L689 395"
      fill="none"
      stroke="#fffcf2"
      strokeWidth="24"
    />
    <g transform="translate(659 295) rotate(-22)">
      <rect x="-18" y="-44" width="36" height="88" rx="3" fill="#ccb795" />
      <path d="M0-44V44" stroke="#faf8eb" strokeWidth="26" />
      <path d="M0-43V43" stroke="#d7c9a6" strokeWidth="2" strokeDasharray="8 8" />
    </g>
    <path d={street} fill="none" stroke="#daccb4" strokeWidth="44" strokeLinecap="round" />
    <path d={street} fill="none" stroke="#fffcf2" strokeWidth="40" strokeLinecap="round" />
    {[
      [31, 76],
      [53, 91],
      [83, 92],
      [122, 115],
      [157, 130],
      [25, 170],
      [62, 224],
      [183, 207],
      [237, 129],
      [224, 146],
      [322, 62],
      [389, 40],
      [416, 56],
      [434, 37],
      [380, 45],
      [476, 40],
      [714, 67],
      [738, 94],
      [720, 156],
      [685, 150],
      [323, 220],
      [310, 240],
      [363, 275],
      [272, 308],
      [302, 328],
      [215, 342],
      [34, 300],
      [49, 323],
      [175, 355],
      [415, 318],
      [432, 333],
      [449, 296],
      [472, 328],
      [454, 365],
      [535, 277],
      [552, 287],
      [573, 260],
      [744, 342],
      [714, 318],
      [50, 23],
      [682, 30],
    ].map(([x, y], i) => (
      <use
        key={i}
        href={i % 4 ? '#tree' : '#bush'}
        transform={
          'translate(' +
          x +
          ' ' +
          y +
          ') scale(' +
          (i % 3 === 0 ? 0.85 : i % 3 === 1 ? 1.13 : 1) +
          ')'
        }
      />
    ))}
    <g stroke="#c9bba2" strokeWidth="3">
      {[0, 6, 12, 18, 24].map((x) => (
        <path key={x} d={'M' + (187 + x) + ' 249v26m' + 339 + ' -193v24'} />
      ))}
    </g>
    <g fill="#fffcf5" stroke="#eadbc6" strokeWidth="1">
      <rect x="67" y="276" width="106" height="36" rx="12" />
      <rect x="600" y="108" width="84" height="36" rx="12" />
    </g>
    <g fill="#293a33" fontWeight="700" textAnchor="middle" fontSize="21">
      <text x="120" y="301">
        Pickup
      </text>
      <text x="642" y="133">
        Home
      </text>
    </g>
    <use href="#shop" x="120" y="251" />
    <use href="#house" x="642" y="84" />
  </g>
)
const fixes: Record<number, number[]> = {
  1: [0.105, 183, 262],
  2: [0.46, 355, 171],
  3: [0.55, 406, 171],
  4: [0.66, 473, 163],
  5: [0.81, 544, 97],
}
export const Neighborhood = memo(function Neighborhood({
  revision,
  stale,
}: {
  revision?: number | null
  stale: boolean
}) {
  const [progress, x, y] = revision ? fixes[revision] || [] : []
  return (
    <figure className="neighborhood">
      <svg
        viewBox="0 0 760 380"
        role="img"
        aria-label={
          stale
            ? 'Pickup and home. Rider hidden until a new location arrives.'
            : 'Illustration of the route from the restaurant to home.'
        }
      >
        {symbols}
        {scenery}
        <g fill="none" strokeLinecap="round">
          <path d={street} stroke="#b52920" strokeWidth="6" strokeDasharray="8 13" />
          {progress && !stale && (
            <path
              d={street}
              pathLength="1"
              stroke="#bd2d22"
              strokeWidth="8"
              strokeDasharray={progress + ' 1'}
            />
          )}
          {[
            [120, 262],
            [642, 94],
          ].map(([cx, cy]) => (
            <circle key={cx} cx={cx} cy={cy} r="8" fill="white" stroke="#b52920" strokeWidth="5" />
          ))}
        </g>
        {x && !stale && <use href="#scooter" x={x} y={y} className="scooter" />}
      </svg>
      <figcaption>Illustrative route</figcaption>
    </figure>
  )
})
