import { motion } from 'framer-motion';
import { useNavigate } from 'react-router-dom';
import { useEffect, useState } from 'react';
import { Brain, ArrowLeft } from 'lucide-react';
import { Card } from '../components/ui/card';
import { API_URL } from '../config';

interface Extraction {
    total: number;
    degraded: number;
    avg_confidence: number | null;
    rejected_citations: number;
    by_producer: Record<string, number>;
}

export const Agent4 = () => {
    const navigate = useNavigate();
    const [stats, setStats] = useState<Extraction | null>(null);

    useEffect(() => {
        fetch(`${API_URL}/api/obligations?limit=1`)
            .then(res => res.json())
            .then(setStats)
            .catch(err => console.error('Failed to fetch obligations:', err));
    }, []);

    const n = (v: number | null | undefined, suffix = '') => (v == null ? '—' : `${v}${suffix}`);

    return (
        <div className="min-h-screen bg-gray-900 text-white">
            <div className="bg-gray-800 border-b border-gray-700">
                <div className="max-w-7xl mx-auto px-6 py-8">
                    <motion.button onClick={() => navigate('/dashboard')} className="mb-6 flex items-center gap-2 text-gray-400 hover:text-white transition-colors" whileHover={{ x: -5 }}>
                        <ArrowLeft className="w-5 h-5" />Back to Dashboard
                    </motion.button>
                    <div className="flex items-center gap-6">
                        <div className="p-4 bg-orange-600/20 rounded-2xl"><Brain className="w-12 h-12 text-orange-400" /></div>
                        <div>
                            <h1 className="text-4xl font-bold mb-2">Agent 4: Legal Intelligence LLM</h1>
                            <p className="text-gray-400 text-lg">Multi-LLM Ensemble for Obligation Extraction</p>
                        </div>
                    </div>
                </div>
            </div>
            <div className="max-w-7xl mx-auto px-6 py-16">
                <div className="mb-12 p-8 bg-gradient-to-r from-orange-900/30 to-yellow-900/30 border border-orange-500/30 rounded-2xl">
                    <h2 className="text-2xl font-bold mb-4 text-orange-400">🌍 Global Novelty</h2>
                    <p className="text-gray-300 text-lg leading-relaxed mb-4">
                        World's first <span className="font-bold text-orange-400">multi-LLM ensemble system</span> (Gemini + Claude + GPT-4) 
                        for regulatory obligation extraction with evidence linking and confidence scoring.
                    </p>
                    <div className="bg-orange-500/10 border-l-4 border-orange-500 p-4 rounded">
                        <p className="text-sm text-orange-300 font-semibold">
                            💡 Why It Matters: Extracts actionable obligations with source citations, enabling automated compliance tracking.
                        </p>
                    </div>
                </div>
                <div className="grid grid-cols-1 lg:grid-cols-2 gap-12">
                    <div>
                        <h2 className="text-3xl font-bold mb-6">Overview</h2>
                        <p className="text-gray-300 text-lg leading-relaxed mb-8">
                            Agent 4 uses multiple state-of-the-art LLMs in ensemble to extract compliance obligations 
                            from regulatory documents with high accuracy and evidence linking.
                        </p>
                        <h3 className="text-2xl font-bold mb-4">Key Features</h3>
                        <ul className="space-y-3 text-gray-300">
                            <li className="flex items-start gap-3"><div className="w-2 h-2 bg-orange-500 rounded-full mt-2" /><span><strong>Provider fallback chain:</strong> Gemini first, then Claude or GPT-4 if configured — a chain, not a vote. With no provider reachable the stage degrades and writes zero obligations.</span></li>
                            <li className="flex items-start gap-3"><div className="w-2 h-2 bg-orange-500 rounded-full mt-2" /><span><strong>Evidence Linking:</strong> Source citations with character offsets</span></li>
                            <li className="flex items-start gap-3"><div className="w-2 h-2 bg-orange-500 rounded-full mt-2" /><span><strong>Confidence Scoring:</strong> Probabilistic output with reasoning</span></li>
                            <li className="flex items-start gap-3"><div className="w-2 h-2 bg-orange-500 rounded-full mt-2" /><span><strong>Structured Output:</strong> JSON schema validation</span></li>
                            <li className="flex items-start gap-3"><div className="w-2 h-2 bg-orange-500 rounded-full mt-2" /><span><strong>Domain Fine-tuning:</strong> Compliance-specific prompts</span></li>
                        </ul>
                    </div>
                    <div className="space-y-6">
                        {/* Live, from /api/obligations. These four numbers used to be
                            "1,842" and "89%", written into this file. */}
                        <Card className="bg-gray-800/50 border-gray-700 p-6">
                            <h3 className="text-xl font-semibold mb-4">Extraction Stats</h3>
                            <div className="space-y-4">
                                <div><div className="flex justify-between mb-2"><span className="text-gray-400">Obligations Extracted</span><span className="font-bold">{n(stats?.total)}</span></div></div>
                                <div><div className="flex justify-between mb-2"><span className="text-gray-400">Avg Confidence</span><span className="font-bold text-green-400">{stats?.avg_confidence == null ? '—' : `${Math.round(stats.avg_confidence * 100)}%`}</span></div></div>
                                <div>
                                    <div className="flex justify-between mb-2">
                                        <span className="text-gray-400">Produced While Degraded</span>
                                        <span className="font-bold text-yellow-400">{n(stats?.degraded)}</span>
                                    </div>
                                    <p className="text-xs text-gray-500">
                                        Written without model judgement. Not the same fact as an extracted one.
                                    </p>
                                </div>
                                <div>
                                    <div className="flex justify-between mb-2">
                                        <span className="text-gray-400">Rejected Citations</span>
                                        <span className="font-bold text-red-400">{n(stats?.rejected_citations)}</span>
                                    </div>
                                    <p className="text-xs text-gray-500">
                                        Quotes the model produced that were not in the source document. Never persisted
                                        as obligations; counted into the run's fabrication rate.
                                    </p>
                                </div>
                                <div>
                                    <p className="text-gray-400 mb-2">Produced by</p>
                                    {stats && Object.keys(stats.by_producer || {}).length > 0 ? (
                                        Object.entries(stats.by_producer).map(([model, count]) => (
                                            <div key={model} className="flex justify-between text-sm">
                                                <span className="text-gray-300">{model}</span>
                                                <span className="font-bold">{count}</span>
                                            </div>
                                        ))
                                    ) : (
                                        <p className="text-sm text-gray-500">Nothing extracted yet.</p>
                                    )}
                                </div>
                            </div>
                        </Card>
                    </div>
                </div>
                <div className="mt-16 text-center">
                    <div className="inline-flex items-center gap-3 bg-green-900/20 border border-green-500/30 px-8 py-4 rounded-full">
                        <div className="w-3 h-3 bg-green-500 rounded-full animate-pulse" />
                        <span className="text-green-400 font-semibold text-lg">Agent 4: Operational & Extracting</span>
                    </div>
                </div>
            </div>
        </div>
    );
};
