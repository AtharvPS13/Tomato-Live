import { Package } from 'lucide-react'

// A public label from the random UUID suffix. Never use it as proof of delivery.
export function Parcel({ id, kitchen = false }: { id: string; kitchen?: boolean }) {
  const key = id.slice(-12).toUpperCase()
  return (
    <section className="parcel-label">
      <strong>
        <Package size={17} /> Parcel label
      </strong>
      <code translate="no">TL-{key.slice(0, 4)}-{key.slice(4, 8)}-{key.slice(8)}</code>
      {kitchen && <small>Write only this label on the bag. Leave off names, addresses and phone numbers.</small>}
    </section>
  )
}
