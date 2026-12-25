// Original menu illustrations, rendered locally even when remote images are blocked.
const garnish = (
  <g fill="#27894d">
    <path d="M0 0Q-17 3-18-12Q-1-13 0 0M0 0Q-3-16 8-18Q16-6 0 0M0 0Q15-12 20-2Q11 10 0 0" />
  </g>
)
const steam = (
  <path
    d="M-20-28q-8-8 0-16t0-15 M0-33q-9-9 0-18t0-16 M20-28q-8-8 0-16t0-15"
    fill="none"
    stroke="#fff9e9"
    strokeWidth="4"
    strokeLinecap="round"
  />
)
const art: Record<string, React.ReactNode> = {
  tawa: (
    <g>
      <path
        d="M-72 2q-36-14-22-29q13-11 32 11M72 2q36-14 22-29q-13-11-32 11"
        fill="none"
        stroke="#82391a"
        strokeWidth="8"
      />
      <path d="M-76-6Q-77 55 0 55T76-6" fill="#944320" />
      <path d="M-66-5Q-65 44 0 46T66-5" fill="#c66328" />
      <ellipse cy="-7" rx="78" ry="32" fill="#ffdf9b" />
      <ellipse cy="-6" rx="70" ry="26" fill="#be3b14" />
      <path
        d="M-55 0C-30-24 55-27 48-3S-33 13-32-1S31-16 27 0"
        fill="none"
        stroke="#fff1bd"
        strokeWidth="4"
      />
      {[-42, -16, 12, 40].map((x, i) => (
        <g key={x} transform={`translate(${x} ${i % 2 ? -14 : 3}) rotate(${i % 2 ? 12 : -14})`}>
          <rect x="-11" y="-9" width="23" height="19" rx="4" fill="#e79232" />
          <rect x="-11" y="-13" width="23" height="17" rx="4" fill="#ffe6a5" />
        </g>
      ))}
      <g transform="translate(3 -4)">{garnish}</g>
    </g>
  ),
  slice: (
    <g transform="rotate(-14) scale(1 .84)">
      <circle r="78" fill="#ad4922" />
      <circle cy="-5" r="78" fill="#ef9a3c" />
      <circle cy="-5" r="67" fill="#c43d1d" />
      <circle cy="-5" r="61" fill="#ffdb76" />
      {[0, 60, 120, 180, 240, 300].map((a) => (
        <g key={a} transform={`rotate(${a} 0 -5)`}>
          <path d="M0-5V-82" stroke="#b45620" strokeWidth="2.7" />
          <circle cx="21" cy="-42" r="13" fill="#fff4bf" />
          <circle cx="19" cy="-44" r="10" fill="#d44321" />
          <circle cx="11" cy="-24" r="4" fill="#ba5420" />
          <g transform="translate(31 -22) scale(.56)">{garnish}</g>
        </g>
      ))}
    </g>
  ),
  idli: (
    <g transform="rotate(-12)">
      <path d="M-104 30Q-58-106 111-29Q56 104-104 30" fill="#307a44" />
      <path
        d="M-95 29L104-28M-60 19L-46-17M-40 13L-1 39M53-13L66-36"
        stroke="#75ac5e"
        strokeWidth="3"
      />
      {[-48, -4, 39].map((x, i) => (
        <g key={x} transform={`translate(${x} ${i === 1 ? 17 : -14})`}>
          <ellipse rx="34" ry="23" fill="#d9b575" />
          <ellipse cy="-5" rx="34" ry="23" fill="#fff3d6" />
          <ellipse cy="-9" rx="24" ry="14" fill="#f2af58" />
          <g transform="scale(.55)">{garnish}</g>
        </g>
      ))}
    </g>
  ),
  wok: (
    <g>
      <path d="M3 5L83-64M17 2L99-50" stroke="#582c20" strokeWidth="6" strokeLinecap="round" />
      <ellipse rx="74" ry="26" fill="#fcf6d5" />
      {[-49, -32, -17, 0, 18, 35].map((x, i) => (
        <g key={x} transform={`translate(${x} ${i % 2 ? 0 : 5})`}>
          <path
            d="M-12 2Q-17-38 1-29T18-13T28 4M-12 7Q-8-24 1-18T20 9"
            fill="none"
            stroke="#f7b345"
            strokeWidth="7"
            strokeLinecap="round"
          />
          <path d="M-9-2L-2-19" stroke={i % 2 ? '#2d8035' : '#b33117'} strokeWidth="5" />
        </g>
      ))}
      <path d="M-75 0Q-61 55 0 55T75 0Q0 20-75 0" fill="#ab3321" />
      <path d="M-65 18Q0 35 65 18" stroke="#ffbf57" strokeWidth="5" fill="none" />
      <g transform="translate(-17 -24)">{garnish}</g>
    </g>
  ),
  dum: (
    <g>
      {steam}
      <path d="M-66-7Q-95 54 0 54T66-7" fill="#6b342c" />
      <path d="M-72 9Q0 38 72 9M-72 18Q0 47 72 18" stroke="#e59b49" strokeWidth="4" fill="none" />
      <ellipse rx="77" ry="21" cy="-8" fill="#ba632e" />
      <ellipse rx="69" ry="18" cy="-10" fill="#502420" />
      <path d="M-63-11Q-4-69 62-11Q0 11-63-11" fill="#ffd87b" />
      {Array.from({ length: 34 }, (_, i) => (
        <path
          key={i}
          d="M-3 0l5-2"
          strokeLinecap="round"
          stroke={['#fff5ce', '#ea792b', '#aa461f'][i % 3]}
          strokeWidth="3.5"
          transform={`translate(${((i * 17) % 100) - 50} ${-9 - ((i * 13) % 22)}) rotate(${i * 42})`}
        />
      ))}
      <g transform="translate(5 -23)">{garnish}</g>
    </g>
  ),
  scoop: (
    <g>
      <path d="M-54-5L-12 40V49L-32 56H32L12 49V40L54-5" fill="#c85863" />
      <path d="M-26 6L-9 33" stroke="#ffbdaf" strokeWidth="7" strokeLinecap="round" />
      <path d="M23-12L59-57" stroke="#bc6430" strokeWidth="14" />
      <path d="M34-17L25-27M43-28L34-38M52-39L43-49M61-50L52-60" stroke="#ffe2ac" strokeWidth="5" />
      <circle r="29" cy="-32" fill="#fff4cc" />
      <circle r="29" cx="-27" cy="-12" fill="#fa8a92" />
      <circle r="29" cx="25" cy="-10" fill="#a85037" />
      <path d="M-55-1Q0 11 55-1Q36 34 0 37Q-32 34-55-1" fill="#eb7674" />
      <path
        d="M-25-40Q-17-67 9-60Q25-54 26-37Q22-25 13-40Q7-49 0-37Q-5-25-12-40Q-22-32-25-40"
        fill="#773024"
      />
      <path d="M0-60Q1-73 13-76" stroke="#397354" strokeWidth="3" fill="none" />
      <circle cy="-60" r="9" fill="#ce2523" />
    </g>
  ),
}
export function DishArt({ name }: { name: string }) {
  return (
    <span className={'dish-art ' + name} aria-hidden="true">
      <svg viewBox="-180 -88 360 176" focusable="false">
        <circle r="76" fill="#fff" opacity=".23" />
        <ellipse cy="55" rx="78" ry="10" fill="#683113" opacity=".14" />
        <path
          fill="currentColor"
          d="M-117-59l4 13 12 4-12 4-4 13-4-13-12-4 12-4zm231 69 3 10 10 3-10 3-3 10-3-10-10-3 10-3z"
        />
        <circle cx="107" cy="-38" r="5" fill="currentColor" />
        <circle cx="-111" cy="28" r="4" fill="currentColor" />
        {art[name]}
      </svg>
    </span>
  )
}
