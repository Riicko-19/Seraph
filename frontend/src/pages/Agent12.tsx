import { motion } from 'framer-motion';
import { useNavigate } from 'react-router-dom';
import { Cpu, ArrowLeft } from 'lucide-react';
import { NotShipped } from '../components/ui/NotShipped';

export const Agent12 = () => {
  const navigate = useNavigate();
  return (
    <div className="min-h-screen bg-gray-900 text-white">
      <div className="bg-gray-800 border-b border-gray-700">
        <div className="max-w-7xl mx-auto px-6 py-8">
          <motion.button onClick={() => navigate('/dashboard')} className="mb-6 flex items-center gap-2 text-gray-400 hover:text-white transition-colors" whileHover={{ x: -5 }}>
            <ArrowLeft className="w-5 h-5" />Back to Dashboard
          </motion.button>
          <div className="flex items-center gap-6">
            <div className="p-4 bg-gradient-to-r from-pink-600/20 to-red-600/20 rounded-2xl"><Cpu className="w-12 h-12 text-pink-400" /></div>
            <div>
              <h1 className="text-4xl font-bold mb-2">Agent 12: Orchestrator</h1>
              <p className="text-gray-400 text-lg">LangGraph Intelligent Coordination</p>
            </div>
          </div>
        </div>
      </div>
      <div className="max-w-7xl mx-auto px-6 py-16">
        <NotShipped kind="removed" reason="Agent 12 was deleted in the rescue. Every one of its _run_agent_N methods was a 0.1-second sleep followed by a hardcoded success result -- it reported a successful twelve-agent pipeline without calling a single agent. seraphs/pipeline.py does the orchestration now." />
        <div className="mb-12 p-8 bg-gradient-to-r from-pink-900/30 to-purple-900/30 border border-pink-500/30 rounded-2xl">
          <h2 className="text-2xl font-bold mb-4 text-pink-400">🌍 Global Novelty</h2>
          <p className="text-gray-300 text-lg leading-relaxed mb-4">
            First <span className="font-bold text-pink-400">LangGraph-based orchestration system</span> for multi-agent compliance,
            coordinating 12 specialized agents with intelligent routing and failure recovery.
          </p>
          <div className="bg-pink-500/10 border-l-4 border-pink-500 p-4 rounded">
            <p className="text-sm text-pink-300 font-semibold">
              💡 Why It Matters: Seamlessly coordinates all 12 agents, ensuring efficient workflow execution and system reliability.
            </p>
          </div>
        </div>
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-12">
          <div>
            <h2 className="text-3xl font-bold mb-6">Overview</h2>
            <p className="text-gray-300 text-lg leading-relaxed mb-8">
              Agent 12 is the brain of Seraphs, orchestrating all 12 agents using LangGraph for intelligent
              workflow management and Redis Streams for messaging.
            </p>
            <h3 className="text-2xl font-bold mb-4">Key Features</h3>
            <ul className="space-y-3 text-gray-300">
              <li className="flex items-start gap-3"><div className="w-2 h-2 bg-pink-500 rounded-full mt-2" /><span><strong>LangGraph Orchestration:</strong> State machine workflow management</span></li>
              <li className="flex items-start gap-3"><div className="w-2 h-2 bg-pink-500 rounded-full mt-2" /><span><strong>Redis Streams:</strong> Event-driven messaging</span></li>
              <li className="flex items-start gap-3"><div className="w-2 h-2 bg-pink-500 rounded-full mt-2" /><span><strong>Dynamic Routing:</strong> Intelligent agent selection</span></li>
              <li className="flex items-start gap-3"><div className="w-2 h-2 bg-pink-500 rounded-full mt-2" /><span><strong>Load Balancing:</strong> Distributed workload management</span></li>
              <li className="flex items-start gap-3"><div className="w-2 h-2 bg-pink-500 rounded-full mt-2" /><span><strong>Failure Recovery:</strong> Automatic retry and fallback</span></li>
            </ul>
          </div>
          <div className="space-y-6">
            <div className="bg-gray-800/50 border border-gray-700 rounded-xl p-6">
              <h3 className="text-xl font-semibold mb-2">Metrics</h3>
              <p className="text-gray-400">
                None. This agent produces no output, so there is nothing to measure. The
                numbers that used to sit here were hardcoded in this file.
              </p>
            </div>
          </div>
        </div>
        <div className="mt-16 text-center">
          <div className="inline-flex items-center gap-3 bg-gray-800/60 border border-gray-600 px-8 py-4 rounded-full">
            <div className="w-3 h-3 bg-gray-500 rounded-full" />
            <span className="text-gray-300 font-semibold text-lg">Agent 12: Removed</span>
          </div>
        </div>
      </div>
    </div>
  );
};
