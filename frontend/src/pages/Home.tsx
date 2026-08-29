import { motion } from 'framer-motion';
import { useEffect, useState } from 'react';
import { FloatingCard } from '../components/ui/FloatingCard';
import { SunsetButton } from '../components/ui/SunsetButton';
import { StatusIndicator } from '../components/ui/StatusIndicator';
import { GlassPanel } from '../components/ui/GlassPanel';
import { Shield, Zap, TrendingUp, Clock, RefreshCw } from 'lucide-react';
import { getAgentColor } from '../theme';

import { API_URL } from '../config';

interface AgentStatus {
    id: number;
    name: string;
    // What the backend reports for this agent. `removed` and `not_implemented`
    // are first-class: three of these agents were deleted for simulating their
    // own output and five are on disk wired to nothing. Rendering them as
    // "active" is the failure this rescue exists to undo.
    state: 'operational' | 'not_implemented' | 'removed';
    status: 'active' | 'warning' | 'error' | 'idle';
    note?: string;
}

interface Activity {
    time: string;
    text: string;
    status: string;
}

interface SystemMetrics {
    sources_monitored: number;
    obligations_extracted: number;
    obligations_degraded: number;
    avg_confidence: number | null;
    rejected_citations: number;
}

const AGENT_DOT: Record<string, AgentStatus['status']> = {
    operational: 'active',
    not_implemented: 'idle',
    removed: 'error',
};

const LABEL: Record<string, string> = {
    operational: 'running',
    not_implemented: 'not implemented',
    removed: 'removed',
};

export const Home = () => {
    const [agents, setAgents] = useState<AgentStatus[]>([]);
    const [activities, setActivities] = useState<Activity[]>([]);
    const [metrics, setMetrics] = useState<SystemMetrics | null>(null);
    const [loading, setLoading] = useState(true);
    const [lastUpdate, setLastUpdate] = useState<Date>(new Date());

    // Fetch system health and agent status
    const fetchAgentStatus = async () => {
        try {
            const response = await fetch(`${API_URL}/api/health`);
            const data = await response.json();

            // The list comes from the backend, names included. The old version
            // hardcoded twelve entries and asked whether each was 'operational'
            // -- against an endpoint that answered yes for all twelve,
            // including three agents that had been deleted.
            const detail = data.agent_detail || {};
            setAgents(
                Object.entries(detail).map(([key, meta]: [string, any]) => ({
                    id: Number(key.replace('agent_', '')),
                    name: meta.name,
                    state: meta.status,
                    status: AGENT_DOT[meta.status] ?? 'idle',
                    note: meta.note,
                })).sort((a, b) => a.id - b.id)
            );
        } catch (error) {
            console.error('Failed to fetch agent status:', error);
        }
    };

    // Fetch system metrics
    const fetchMetrics = async () => {
        try {
            const response = await fetch(`${API_URL}/api/metrics`);
            const data = await response.json();
            setMetrics(data);
        } catch (error) {
            console.error('Failed to fetch metrics:', error);
        }
    };

    // Real runs from the ledger. This used to be five invented lines --
    // "MAAD debate completed", "Blockchain anchor created" -- naming agents
    // that no longer exist, timestamped with arithmetic on the clock.
    const fetchActivities = async () => {
        try {
            const response = await fetch(`${API_URL}/admin/runs?limit=5`);
            const data = await response.json();
            setActivities((data.runs || []).map((run: any) => ({
                time: run.started_at ? new Date(run.started_at).toLocaleString() : 'not started',
                text: `${run.run_id} — ${run.outcome ?? 'in progress'}`
                    + (run.notes ? ` (${run.notes})` : '')
                    + (run.fabrication_rate == null
                        ? ''
                        : ` · fabrication rate ${Math.round(run.fabrication_rate * 100)}%`),
                status: run.outcome === 'success' ? 'success' : 'warning',
            })));
        } catch (error) {
            console.error('Failed to fetch runs:', error);
        }
    };

    // Initial load
    useEffect(() => {
        const loadData = async () => {
            setLoading(true);
            await Promise.all([
                fetchAgentStatus(),
                fetchMetrics(),
            ]);
            await fetchActivities();
            setLoading(false);
            setLastUpdate(new Date());
        };

        loadData();

        // Auto-refresh every 30 seconds
        const interval = setInterval(() => {
            fetchAgentStatus();
            fetchMetrics();
            fetchActivities();
            setLastUpdate(new Date());
        }, 30000);

        return () => clearInterval(interval);
    }, []);

    const handleRefresh = async () => {
        setLoading(true);
        await Promise.all([
            fetchAgentStatus(),
            fetchMetrics(),
        ]);
        await fetchActivities();
        setLoading(false);
        setLastUpdate(new Date());
    };

    // Every tile is a count from the database, and a dash when there is nothing
    // to count. The previous four were '20+', '95%', '1.01s' and '$60' -- three
    // of them literals with no data behind them at all.
    const stats = [
        { label: 'Sources Monitored', value: metrics?.sources_monitored ?? '—', icon: Shield },
        {
            label: 'Avg Confidence',
            value: metrics?.avg_confidence == null ? '—' : `${Math.round(metrics.avg_confidence * 100)}%`,
            icon: TrendingUp,
        },
        { label: 'Obligations Extracted', value: metrics?.obligations_extracted ?? '—', icon: Zap },
        { label: 'Rejected Citations', value: metrics?.rejected_citations ?? '—', icon: Clock },
    ];

    if (loading && agents.length === 0) {
        return (
            <div className="flex items-center justify-center min-h-screen">
                <div className="text-center">
                    <RefreshCw className="w-12 h-12 animate-spin mx-auto mb-4 text-coral-flame" />
                    <p className="text-gray-400">Loading system data...</p>
                </div>
            </div>
        );
    }

    return (
        <div className="space-y-8">
            {/* Hero Section with Sunset Glow */}
            <motion.div
                className="relative overflow-hidden rounded-3xl bg-gradient-to-r from-[#FF5F6D] to-[#FFC371] p-12 text-white"
                initial={{ opacity: 0, y: 20 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.5 }}
            >
                {/* Animated Background Pattern */}
                <div className="absolute inset-0 opacity-20">
                    {[...Array(20)].map((_, i) => (
                        <motion.div
                            key={i}
                            className="absolute w-2 h-2 bg-white rounded-full"
                            style={{
                                left: `${Math.random() * 100}%`,
                                top: `${Math.random() * 100}%`,
                            }}
                            animate={{
                                y: [0, -30, 0],
                                opacity: [0.3, 1, 0.3],
                            }}
                            transition={{
                                duration: 3 + Math.random() * 2,
                                repeat: Infinity,
                                delay: Math.random() * 2,
                            }}
                        />
                    ))}
                </div>

                <div className="relative z-10">
                    <motion.div
                        className="flex items-center justify-between mb-6"
                        initial={{ opacity: 0, x: -20 }}
                        animate={{ opacity: 1, x: 0 }}
                        transition={{ delay: 0.2 }}
                    >
                        <div className="flex items-center gap-4">
                            <Shield className="w-16 h-16" />
                            <div>
                                <h1 className="text-5xl font-bold mb-2">SERAPHS 2.0</h1>
                                <p className="text-xl opacity-90">
                                    Multi-Agent Compliance Intelligence System
                                </p>
                            </div>
                        </div>

                        <button
                            onClick={handleRefresh}
                            className="p-3 bg-white/20 hover:bg-white/30 rounded-xl transition-all"
                            disabled={loading}
                        >
                            <RefreshCw className={`w-6 h-6 ${loading ? 'animate-spin' : ''}`} />
                        </button>
                    </motion.div>

                    <motion.p
                        className="text-lg opacity-90 max-w-2xl mb-8"
                        initial={{ opacity: 0 }}
                        animate={{ opacity: 1 }}
                        transition={{ delay: 0.4 }}
                    >
                        {agents.filter(a => a.state === 'operational').length} of {agents.length} agents
                        are implemented and running. They monitor {metrics?.sources_monitored ?? 0} regulatory
                        sources: fetch, hash, diff, and extract obligations whose every citation is
                        checked against the source document.
                    </motion.p>

                    <motion.div
                        className="flex items-center gap-4"
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: 0.6 }}
                    >
                        <SunsetButton className="bg-white/20 hover:bg-white/30 backdrop-blur-sm">
                            View Live Pipeline →
                        </SunsetButton>
                        <p className="text-sm opacity-75">
                            Last updated: {lastUpdate.toLocaleTimeString()}
                        </p>
                    </motion.div>
                </div>
            </motion.div>

            {/* Stats Grid */}
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
                {stats.map((stat, index) => {
                    const Icon = stat.icon;
                    return (
                        <FloatingCard key={stat.label}>
                            <motion.div
                                initial={{ opacity: 0, scale: 0.9 }}
                                animate={{ opacity: 1, scale: 1 }}
                                transition={{ delay: 0.1 * index }}
                            >
                                <div className="flex items-center gap-4 mb-4">
                                    <div className="p-3 bg-gradient-to-r from-[#FF5F6D] to-[#FFC371] rounded-xl">
                                        <Icon className="w-6 h-6 text-white" />
                                    </div>
                                    <div>
                                        <p className="text-3xl font-bold gradient-text">
                                            {stat.value}
                                        </p>
                                        <p className="text-sm text-gray-400">{stat.label}</p>
                                    </div>
                                </div>
                            </motion.div>
                        </FloatingCard>
                    );
                })}
            </div>

            {/* System Status */}
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                {/* Agent Status */}
                <GlassPanel>
                    <h2 className="text-2xl font-bold mb-6 flex items-center gap-3">
                        <Zap className="w-6 h-6 text-coral-flame" />
                        Agent Status
                        {loading && <RefreshCw className="w-4 h-4 animate-spin" />}
                    </h2>
                    <div className="grid grid-cols-2 gap-4">
                        {agents.map((agent, index) => {
                            const color = getAgentColor(agent.id);
                            return (
                                <motion.div
                                    key={agent.id}
                                    className="flex items-center gap-3 p-3 bg-white/5 rounded-lg"
                                    initial={{ opacity: 0, x: -20 }}
                                    animate={{ opacity: 1, x: 0 }}
                                    transition={{ delay: 0.05 * index }}
                                >
                                    <div
                                        className={`w-2 h-2 rounded-full ${agent.state === 'operational' ? 'animate-pulse' : ''}`}
                                        style={{
                                            backgroundColor: agent.state === 'operational' ? color.bg : '#4B5563',
                                        }}
                                    />
                                    <div className="flex-1">
                                        <p className="text-sm font-medium">Agent {agent.id}</p>
                                        <p className="text-xs text-gray-400">{agent.name}</p>
                                        <p
                                            className={`text-xs mt-1 ${agent.state === 'operational' ? 'text-green-400' : 'text-gray-500'}`}
                                            title={agent.note}
                                        >
                                            {LABEL[agent.state] ?? agent.state}
                                        </p>
                                    </div>
                                    <StatusIndicator status={agent.status} />
                                </motion.div>
                            );
                        })}
                    </div>
                </GlassPanel>

                {/* Recent Activity */}
                <GlassPanel>
                    <h2 className="text-2xl font-bold mb-6 flex items-center gap-3">
                        <Clock className="w-6 h-6 text-peach-glow" />
                        Recent Activity
                    </h2>
                    <div className="space-y-4">
                        {activities.map((activity, index) => (
                            <motion.div
                                key={index}
                                className="flex items-start gap-3 p-3 bg-white/5 rounded-lg"
                                initial={{ opacity: 0, x: 20 }}
                                animate={{ opacity: 1, x: 0 }}
                                transition={{ delay: 0.05 * index }}
                            >
                                <div className="w-2 h-2 bg-green-500 rounded-full mt-2" />
                                <div className="flex-1">
                                    <p className="text-sm">{activity.text}</p>
                                    <p className="text-xs text-gray-400 mt-1">{activity.time}</p>
                                </div>
                            </motion.div>
                        ))}
                    </div>
                </GlassPanel>
            </div>

            {/* Quick Actions */}
            <FloatingCard>
                <h2 className="text-2xl font-bold mb-6">Quick Actions</h2>
                <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                    <SunsetButton onClick={handleRefresh}>
                        {loading ? 'Refreshing...' : 'Refresh Data'}
                    </SunsetButton>
                    <SunsetButton className="bg-white/10 hover:bg-white/20">
                        View Obligations
                    </SunsetButton>
                    <SunsetButton className="bg-white/10 hover:bg-white/20">
                        Export Report
                    </SunsetButton>
                </div>
            </FloatingCard>
        </div>
    );
};
