import { AlertTriangle, Trash2 } from 'lucide-react';

/**
 * The banner an agent page shows when the agent behind it does not run.
 *
 * Twelve pages described twelve working agents. Three of those agents were
 * deleted for simulating their own output, and five are on disk wired to
 * nothing. Each of those pages carried a stats card ("Debates Conducted:
 * 1,247") and a green "Operational" pill, both hardcoded in JSX -- no API call
 * was involved, so no backend change could have corrected them.
 *
 * `kind` mirrors the `status` field of /api/health, which is the machine-
 * readable version of the same fact.
 */
export const NotShipped = ({
    kind,
    reason,
}: {
    kind: 'removed' | 'not_implemented';
    reason: string;
}) => {
    const removed = kind === 'removed';
    const Icon = removed ? Trash2 : AlertTriangle;

    return (
        <div
            className={`mb-12 p-6 rounded-2xl border ${removed
                ? 'bg-red-900/20 border-red-500/40'
                : 'bg-yellow-900/20 border-yellow-500/40'
                }`}
        >
            <div className="flex items-start gap-4">
                <Icon className={`w-6 h-6 shrink-0 mt-1 ${removed ? 'text-red-400' : 'text-yellow-400'}`} />
                <div>
                    <h2 className={`text-xl font-bold mb-2 ${removed ? 'text-red-300' : 'text-yellow-300'}`}>
                        {removed ? 'This agent has been removed' : 'This agent is not implemented'}
                    </h2>
                    <p className="text-gray-300 leading-relaxed">{reason}</p>
                    <p className="text-gray-400 text-sm mt-3">
                        Nothing on this page is a measurement. It describes an intended design.
                        Live system state is at <code className="text-gray-300">/api/health</code>.
                    </p>
                </div>
            </div>
        </div>
    );
};
