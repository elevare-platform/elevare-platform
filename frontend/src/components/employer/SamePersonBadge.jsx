import { Link2 } from 'lucide-react'

/**
 * SamePersonBadge - the same person is both a CV in a job's pipeline and an applicant for that
 * job (the email in the CV is their account email). Shown on both rows so they read as one
 * person: "Also applied for this job" on the pipeline row, "Also in your pipeline" on the
 * application. Only ever on a job the person applied to.
 */
export default function SamePersonBadge({ children }) {
  return (
    <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium border bg-indigo-50 text-indigo-700 border-indigo-200">
      <Link2 size={10} aria-hidden="true" />
      {children}
    </span>
  )
}
