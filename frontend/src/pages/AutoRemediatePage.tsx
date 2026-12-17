import { useState, useEffect } from 'react';
import { useAppStore } from '../store/useAppStore';
import { triggerBackup } from '../services/api';
import toast from 'react-hot-toast';
import {
  ShieldCheckIcon,
  CheckCircleIcon,
  ExclamationTriangleIcon,
  ArrowPathIcon,
  PlayIcon,
  XCircleIcon,
  SparklesIcon,
  DocumentMagnifyingGlassIcon,
} from '@heroicons/react/24/outline';
import { useNavigate } from 'react-router-dom';

export default function AutoRemediatePage() {
  const navigate = useNavigate();
  const {
    scanResult, analysisResult, backupResult, setBackupResult,
    roleArn, selectedRegion, currentStep, setCurrentStep, isLoading, setLoading,
    selectedRecommendationId, setSelectedRecommendationId,
  } = useAppStore();

  const [writeRoleArn, setWriteRoleArn] = useState('');
  const [reviewAcknowledged, setReviewAcknowledged] = useState(false);
  const [deployLogs, setDeployLogs] = useState<string[]>([]);
  const [deployOutcome, setDeployOutcome] = useState<{
    status: string;
    applied: Array<{ resource_id: string; type?: string; region?: string; operation?: string; changes?: string[] }>;
    skipped: Array<{ resource_id: string; type?: string; region?: string; reason?: string }>;
    errors: Array<{ resource_id: string; region?: string; operation?: string; error: string }>;
  } | null>(null);
  const [rollbackOutcome, setRollbackOutcome] = useState<{
    status: string;
    rollback_results: Array<{ resource_id: string; resource_type?: string; region?: string; rollback_status: string; operation?: string; rollback_instruction?: string; backup_id?: string; error?: string }>;
    errors: Array<{ resource_id: string; region?: string; error: string }>;
  } | null>(null);

  const effectiveRegion = scanResult?.regions?.[0] || selectedRegion || 'ap-south-1';

  // Reset backupResult if the scan has changed
  useEffect(() => {
    if (backupResult && scanResult?.scanId && backupResult.scanId !== scanResult.scanId) {
      setBackupResult(null);
      setDeployOutcome(null);
      setRollbackOutcome(null);
      setCurrentStep('scripts_ready');
    }
  }, [scanResult?.scanId]);

  const allRecommendations = analysisResult?.analysis?.recommendations || [];
  const selectedRec = allRecommendations.find((r) => r.id === selectedRecommendationId);
  const activeRecommendations = selectedRec ? [selectedRec] : allRecommendations;
  const plannedActions = backupResult?.planned_actions || [];
  const nonReversibleActions = plannedActions.filter((a) => !a.reversible);

  async function handleTakeBackup() {
    if (!writeRoleArn) {
      toast.error('Write Role ARN is required for backup and deployment');
      return;
    }

    setLoading(true);
    setDeployOutcome(null);
    setRollbackOutcome(null);
    setReviewAcknowledged(false);
    setCurrentStep('backing_up');

    try {
      const response = await triggerBackup({
        action: 'backup',
        roleArn: writeRoleArn,
        region: effectiveRegion,
        scanId: scanResult?.scanId,
        recommendationId: analysisResult?.recommendationId,
        recommendations: activeRecommendations,
        architectureData: scanResult,
      });

      if (response.error) {
        toast.error(response.error);
        setCurrentStep('scripts_ready');
      } else {
        setBackupResult(response.data as any);
        setCurrentStep('backup_complete');
        toast.success('Complete config backup taken! Review the Change Set Preview below before approving.');
      }
    } catch (err: any) {
      toast.error(err?.message || 'Backup failed');
      setCurrentStep('scripts_ready');
    } finally {
      setLoading(false);
    }
  }

  async function handleDeploy() {
    if (!writeRoleArn) {
      toast.error('Write Role ARN is required for deployment');
      return;
    }

    setCurrentStep('deploying');
    setDeployOutcome(null);
    const startTs = new Date().toLocaleTimeString();
    setDeployLogs([
      `[${startTs}] [AUTH] Assuming write role ${writeRoleArn}...`,
      `[${startTs}] [EXEC] Sending ${plannedActions.length} planned action(s) to AWS in their exact resource regions...`,
    ]);

    try {
      const response = await triggerBackup({
        action: 'deploy',
        roleArn: writeRoleArn,
        region: effectiveRegion,
        scanId: scanResult?.scanId,
        recommendationId: analysisResult?.recommendationId,
        plannedActions,
        recommendations: activeRecommendations,
        architectureData: scanResult,
        backupResult,
      });

      const now = new Date().toLocaleTimeString();
      if (response.error) {
        setDeployLogs((l) => [...l, `[${now}] [ERROR] ${response.error}`]);
        toast.error(response.error);
        setCurrentStep('failed');
        return;
      }

      const data = response.data as any;
      const result = data?.result || {};
      const applied = result.applied || [];
      const skipped = result.skipped || [];
      const errors = result.errors || [];

      const newLogs: string[] = [];
      applied.forEach((a: any) => {
        newLogs.push(`[${now}] [APPLIED] ${a.resource_id} (${a.region || effectiveRegion}) via ${a.operation}: ${(a.changes || []).join(', ')}`);
      });
      skipped.forEach((s: any) => {
        newLogs.push(`[${now}] [SKIPPED] ${s.resource_id} (${s.region || effectiveRegion}): ${s.reason}`);
      });
      errors.forEach((e: any) => {
        newLogs.push(`[${now}] [ERROR] ${e.resource_id} (${e.region || effectiveRegion})${e.operation ? ` [${e.operation}]` : ''}: ${e.error}`);
      });

      setDeployLogs((l) => [...l, ...newLogs]);
      setDeployOutcome({ status: data?.status || 'unknown', applied, skipped, errors });

      if (data?.status === 'failed' || (errors.length > 0 && applied.length === 0)) {
        toast.error(errors[0]?.error || 'Deployment failed in AWS');
        setCurrentStep('failed');
      } else if (errors.length > 0 || data?.status === 'partial') {
        toast.error(`Deployment completed with ${errors.length} error(s). Review details or click Rollback.`);
        setCurrentStep('failed');
      } else {
        toast.success(`Deployment completed: ${applied.length} change(s) applied in AWS.`);
        setCurrentStep('success');
      }
    } catch (err: any) {
      const now = new Date().toLocaleTimeString();
      const msg = err?.message || 'Deployment failed. Check IAM write role permissions.';
      setDeployLogs((l) => [...l, `[${now}] [ERROR] ${msg}`]);
      toast.error(msg);
      setCurrentStep('failed');
    }
  }

  async function handleRollback() {
    if (!backupResult) return;
    if (!writeRoleArn) {
      toast.error('Write Role ARN is required to execute rollback');
      return;
    }

    setLoading(true);
    try {
      const res = await triggerBackup({
        action: 'rollback',
        roleArn: writeRoleArn,
        region: effectiveRegion,
        scanId: scanResult?.scanId,
        configBackupKey: backupResult.config_export?.config_backup_key,
        plannedActions,
        backupResult,
      });

      if (res.error) {
        toast.error(res.error);
        return;
      }

      const data = res.data as any;
      setRollbackOutcome({
        status: data?.status || 'rollback_completed',
        rollback_results: data?.rollback_results || [],
        errors: data?.errors || [],
      });

      if ((data?.errors || []).length > 0) {
        toast.error(`Rollback finished with ${data.errors.length} error(s).`);
      } else {
        toast.success('Rollback executed! Reversible settings have been restored.');
      }
    } catch (err: any) {
      toast.error(err?.message || 'Rollback failed.');
    } finally {
      setLoading(false);
    }
  }

  if (!analysisResult) {
    return (
      <div className="space-y-6 animate-fade-in">
        <h1 className="text-2xl font-bold text-white">AutoRemediate</h1>
        <div className="card bg-gradient-to-br from-dark-800 to-dark-900 text-center py-16">
          <div className="w-16 h-16 bg-gradient-to-br from-orange-500/20 to-orange-600/10 rounded-2xl flex items-center justify-center mx-auto mb-5 border border-orange-500/20">
            <ShieldCheckIcon className="w-8 h-8 text-orange-400" />
          </div>
          <h2 className="text-lg font-semibold text-white mb-2">No recommendations to apply yet</h2>
          <p className="text-gray-400 text-sm max-w-md mx-auto mb-6 leading-relaxed">
            Run an AI analysis first in RedefineYourArch to identify architecture improvements across the AWS Well-Architected Framework pillars.
            Once recommendations are generated, review the proposed changes and choose which ones to apply.
          </p>
          <button
            onClick={() => navigate('/redefine')}
            className="btn-primary inline-flex items-center gap-2 px-6 py-2.5 shadow-lg shadow-primary-500/20"
          >
            <SparklesIcon className="w-5 h-5" />
            Go to RedefineYourArch
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6 animate-fade-in">
      {/* Header */}
      <div>
        <h1 className="text-2xl font-bold text-white">AutoRemediate</h1>
        <p className="text-gray-400 text-sm mt-1">Safely implement approved changes with automatic backup and rollback</p>
      </div>

      {/* Safety Protocol Grid */}
      <div className="card bg-gradient-to-br from-dark-800 to-dark-900 border-dark-700/60">
        <div className="flex items-center justify-between mb-3">
          <div className="flex items-center gap-2">
            <span className="p-1 rounded-lg bg-emerald-500/20 text-emerald-400 border border-emerald-500/30">
              <ShieldCheckIcon className="w-4 h-4" />
            </span>
            <h2 className="text-xs font-bold text-white uppercase tracking-wider">ArchLens Safety Protocol</h2>
          </div>
          <span className="text-[10px] text-emerald-400 font-semibold bg-emerald-500/10 px-2 py-0.5 rounded-full border border-emerald-500/20">
            Active
          </span>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5">
          <div className="p-2.5 rounded-lg bg-dark-900/80 border border-dark-700/60">
            <span className="text-xs font-bold text-emerald-400 block mb-0.5">1. Pre-Change Snapshots</span>
            <p className="text-[11px] text-gray-400">Automated EBS, RDS, DynamoDB, &amp; S3 backups taken before any changes.</p>
          </div>
          <div className="p-2.5 rounded-lg bg-dark-900/80 border border-dark-700/60">
            <span className="text-xs font-bold text-emerald-400 block mb-0.5">2. Zero-Deletion Policy</span>
            <p className="text-[11px] text-gray-400">Engine strictly modifies or creates resources; never deletes existing infrastructure or data.</p>
          </div>
          <div className="p-2.5 rounded-lg bg-dark-900/80 border border-dark-700/60">
            <span className="text-xs font-bold text-emerald-400 block mb-0.5">3. One-Click Rollback</span>
            <p className="text-[11px] text-gray-400">Instant rollback to pre-change snapshots if changes need to be reverted.</p>
          </div>
          <div className="p-2.5 rounded-lg bg-dark-900/80 border border-dark-700/60">
            <span className="text-xs font-bold text-emerald-400 block mb-0.5">4. Immutable Audit Trail</span>
            <p className="text-[11px] text-gray-400">Every backup and deployment action logged to AWS CloudWatch &amp; DynamoDB.</p>
          </div>
        </div>
      </div>

      {/* Selected Recommendation Filter / Banner */}
      {selectedRec ? (
        <div className="card bg-purple-500/10 border-purple-500/30 flex flex-col sm:flex-row sm:items-center justify-between gap-3 p-4">
          <div>
            <div className="flex items-center gap-2">
              <span className="px-2 py-0.5 rounded text-[11px] font-bold uppercase tracking-wider bg-purple-500/20 text-purple-300 border border-purple-500/30">
                Single-Target Remediation
              </span>
              <span className="text-xs text-gray-400">Pillar: {selectedRec.pillar}</span>
            </div>
            <h3 className="text-sm font-semibold text-white mt-1">{selectedRec.title}</h3>
            <p className="text-xs text-gray-400 mt-0.5">
              Target resources: <span className="font-mono text-gray-300">{selectedRec.affected_resources?.join(', ')}</span>
            </p>
          </div>
          <button
            onClick={() => setSelectedRecommendationId(null)}
            className="text-xs px-3 py-1.5 rounded-lg bg-dark-700 hover:bg-dark-600 text-gray-300 transition-colors self-start sm:self-center shrink-0"
          >
            Show All Recommendations ({allRecommendations.length})
          </button>
        </div>
      ) : allRecommendations.length > 0 ? (
        <div className="card bg-dark-800/60 border-dark-700/60 p-4">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
            <div>
              <span className="text-xs font-semibold text-gray-300 block">Select Specific Remediation Target:</span>
              <p className="text-xs text-gray-500">Choose one recommendation to remediate individually, or proceed with all.</p>
            </div>
            <select
              value={selectedRecommendationId || 'ALL'}
              onChange={(e) => setSelectedRecommendationId(e.target.value === 'ALL' ? null : e.target.value)}
              className="input-field text-xs sm:w-96"
            >
              <option value="ALL">Remediate All ({allRecommendations.length} recommendations)</option>
              {allRecommendations.map((r) => (
                <option key={r.id} value={r.id}>
                  [{r.priority}] {r.title}
                </option>
              ))}
            </select>
          </div>
        </div>
      ) : null}

      {/* Write Role ARN - Required for changes */}
      {!backupResult && (
        <div className="card">
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-lg font-semibold text-white">Deployment Credentials</h2>
            {roleArn && roleArn !== writeRoleArn && (
              <button
                onClick={() => setWriteRoleArn(roleArn)}
                className="text-xs text-primary-400 hover:text-primary-300 font-semibold"
              >
                Use Discovery Role ARN
              </button>
            )}
          </div>
          
          {/* Important Notice */}
          <div className="mb-4 p-3 bg-yellow-500/10 border border-yellow-500/30 rounded-lg flex items-start gap-3">
            <ExclamationTriangleIcon className="w-5 h-5 text-yellow-400 flex-shrink-0 mt-0.5" />
            <div className="text-sm">
              <p className="text-yellow-300 font-medium">Write Access Required for Deployment</p>
              <p className="text-yellow-400/80 mt-1">
                To apply changes and take backups, ArchLens needs an IAM role with <strong>write permissions</strong>. 
                This role should allow creating snapshots, modifying resources, and deploying CloudFormation stacks.
                Note: ArchLens is configured to <strong>never delete</strong> any resources — all operations are 
                create/modify only with automatic backup.
              </p>
            </div>
          </div>

          <div>
            <p className="text-sm text-gray-300 mb-3">
              Provide an IAM Role ARN with remediation update permissions (e.g., AdministratorAccess or specific resource update policies).
            </p>
            <label className="block text-sm font-medium text-gray-300 mb-1">
              AWS IAM Remediation Execution Role ARN <span className="text-red-400">*</span>
            </label>
            <input
              type="text"
              value={writeRoleArn}
              onChange={(e) => setWriteRoleArn(e.target.value)}
              className="input-field font-mono text-sm"
              placeholder=""
            />

            {/read[-_]?only|scan[-_]?role|audit/i.test(writeRoleArn) && (
              <div className="mt-2.5 p-3 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-300 text-xs flex items-start gap-2">
                <ExclamationTriangleIcon className="w-4 h-4 text-amber-400 flex-shrink-0 mt-0.5" />
                <div>
                  <p className="font-semibold text-amber-200">Read-Only Role Detected</p>
                  <p className="text-amber-300/90 mt-0.5">
                    This role appears to be a read-only scan role. Taking pre-change snapshots (e.g. <code className="bg-dark-900 px-1 py-0.5 rounded">dynamodb:CreateBackup</code>, <code className="bg-dark-900 px-1 py-0.5 rounded">ec2:CreateSnapshot</code>) and deploying changes requires write permissions. Please provide a role with backup and change permissions.
                  </p>
                </div>
              </div>
            )}

            <div className="mt-3 p-3 bg-dark-900/60 rounded-lg border border-dark-700/60 text-xs">
              <p className="font-semibold text-gray-300 mb-1">Required Snapshot &amp; Deployment Permissions:</p>
              <ul className="list-disc list-inside text-gray-400 space-y-0.5 font-mono text-[11px]">
                <li>dynamodb:CreateBackup, dynamodb:DescribeBackup</li>
                <li>ec2:CreateSnapshot, ec2:DescribeSnapshots</li>
                <li>rds:CreateDBSnapshot, rds:DescribeDBSnapshots</li>
                <li>cloudformation:CreateChangeSet, cloudformation:ExecuteChangeSet</li>
              </ul>
            </div>
          </div>

          <button
            onClick={handleTakeBackup}
            disabled={isLoading || !writeRoleArn}
            className="btn-primary mt-4 flex items-center gap-2"
          >
            {isLoading ? (
              <>
                <div className="w-4 h-4 border-2 border-white border-t-transparent rounded-full animate-spin" />
                Taking Backups...
              </>
            ) : (
              <>
                <ShieldCheckIcon className="w-5 h-5" />
                Take Backup &amp; Proceed
              </>
            )}
          </button>
        </div>
      )}

      {/* Backup Results */}
      {backupResult && (
        <div className="card">
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-lg font-semibold text-white flex items-center gap-2">
              <CheckCircleIcon className="w-5 h-5 text-green-400" />
              Backups Complete
            </h2>
            <div className="flex items-center gap-2">
              <span className="badge-info">
                {backupResult.backups_taken}/{backupResult.total_resources} backed up
              </span>
              <button
                onClick={() => {
                  setBackupResult(null);
                  setCurrentStep('scripts_ready');
                }}
                className="text-xs px-2.5 py-1 rounded bg-dark-700 hover:bg-dark-600 text-gray-300 transition-colors"
                title="Reset backup status to enter new credentials or select a different recommendation"
              >
                Reset / Change Role
              </button>
            </div>
          </div>

          <div className="space-y-2">
            {backupResult.config_export?.config_backup_key && (
              <div className="p-3 bg-emerald-500/10 rounded-lg border border-emerald-500/20 flex items-center justify-between text-xs">
                <div>
                  <span className="font-semibold text-emerald-300">Complete Live Config Backup (S3): </span>
                  <span className="font-mono text-gray-300">{backupResult.config_export.config_backup_key}</span>
                </div>
                <span className="text-emerald-400 font-semibold">
                  {backupResult.config_export.resources_exported || 0} resource(s)
                </span>
              </div>
            )}
            {backupResult.backups?.map((backup, idx) => (
              <div key={idx} className="flex items-start justify-between p-3 bg-dark-900 rounded-lg border border-dark-700">
                <div className="flex items-start gap-3">
                  {backup.status === 'completed' ? (
                    <CheckCircleIcon className="w-5 h-5 text-green-400 mt-0.5" />
                  ) : (
                    <XCircleIcon className="w-5 h-5 text-red-400 mt-0.5" />
                  )}
                  <div>
                    <p className="text-sm text-white font-medium">
                      {backup.resource_type}: {backup.resource_id}
                      {backup.region && <span className="ml-2 text-xs font-mono text-gray-400">({backup.region})</span>}
                    </p>
                    <p className="text-xs text-gray-500">{backup.backup_type} — {backup.backup_id || 'Snapshot ID pending'}</p>
                    {backup.error && (
                      <div className="mt-1.5 p-2 rounded bg-red-500/10 border border-red-500/20 text-xs">
                        <p className="text-red-400 font-mono text-[11px] break-all">{backup.error}</p>
                      </div>
                    )}
                  </div>
                </div>
                <span className={`badge ${backup.status === 'completed' ? 'badge-low' : 'badge-critical'}`}>
                  {backup.status}
                </span>
              </div>
            ))}
          </div>

          {/* Deploy — requires explicit review acknowledgement first */}
          {currentStep === 'backup_complete' && (
            <div className="mt-6">
              {nonReversibleActions.length > 0 && (
                <div className="mb-4 p-3 rounded-lg bg-amber-500/10 border border-amber-500/30 text-xs text-amber-200 flex items-start gap-2">
                  <ExclamationTriangleIcon className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />
                  <div>
                    <p className="font-semibold text-amber-300">
                      {nonReversibleActions.length} action(s) are Non-Reversible or require manual/IaC deployment
                    </p>
                    <p className="text-amber-300/80 mt-0.5">
                      Review the Reversibility column in the Change Set Preview below before approving.
                    </p>
                  </div>
                </div>
              )}
              <label className="flex items-start gap-2.5 mb-4 cursor-pointer">
                <input
                  type="checkbox"
                  checked={reviewAcknowledged}
                  onChange={(e) => setReviewAcknowledged(e.target.checked)}
                  className="mt-0.5"
                />
                <span className="text-sm text-gray-300">
                  I have reviewed the complete backup, affected resources, exact AWS API actions, and reversibility details below,
                  and I approve deploying them.
                </span>
              </label>
              <div className="flex items-center gap-4">
                <button
                  onClick={handleDeploy}
                  disabled={!reviewAcknowledged || plannedActions.length === 0}
                  className="btn-success flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  <PlayIcon className="w-5 h-5" />
                  Approve &amp; Deploy Changes
                </button>
                <button onClick={() => setCurrentStep('scripts_ready')} className="btn-secondary">
                  Cancel
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* Real-Time Change Set Preview — shown before deploy */}
      {backupResult && currentStep === 'backup_complete' && (
        <div className="card">
          <div className="flex items-center justify-between mb-4">
            <h2 className="text-lg font-semibold text-white flex items-center gap-2">
              <DocumentMagnifyingGlassIcon className="w-5 h-5 text-primary-400" />
              Change Set Preview (Live AWS Action Plan)
            </h2>
            <span className="text-xs text-gray-500 bg-dark-900 px-2.5 py-1 rounded-full">
              {plannedActions.length} planned action{plannedActions.length === 1 ? '' : 's'}
            </span>
          </div>
          {backupResult.plan_error && (
            <div className="mb-4 p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-xs text-red-300">
              <strong>Failed to build action plan:</strong> {backupResult.plan_error}
            </div>
          )}
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-dark-700/50">
                  <th className="text-left py-2.5 px-3 text-xs text-gray-500 font-semibold uppercase tracking-wider">Resource &amp; Region</th>
                  <th className="text-left py-2.5 px-3 text-xs text-gray-500 font-semibold uppercase tracking-wider">AWS API Call</th>
                  <th className="text-left py-2.5 px-3 text-xs text-gray-500 font-semibold uppercase tracking-wider">Planned Change</th>
                  <th className="text-left py-2.5 px-3 text-xs text-gray-500 font-semibold uppercase tracking-wider">Reversibility</th>
                </tr>
              </thead>
              <tbody>
                {plannedActions.map((act, i) => (
                  <tr key={i} className="border-b border-dark-800/50">
                    <td className="py-2.5 px-3">
                      <p className="text-white font-mono text-xs">{act.resource_id}</p>
                      <p className="text-[11px] text-gray-400">{act.resource_type} · {act.region || effectiveRegion}</p>
                    </td>
                    <td className="py-2.5 px-3 font-mono text-xs text-primary-300">
                      {act.auto_remediable ? `${act.service}.${act.operation}` : 'Manual / IaC'}
                    </td>
                    <td className="py-2.5 px-3 text-gray-300 text-xs">{act.summary || act.recommendation_title}</td>
                    <td className="py-2.5 px-3">
                      <span className={`badge ${act.reversible ? 'bg-green-500/20 text-green-300' : 'bg-amber-500/20 text-amber-300'}`}>
                        {act.reversible ? 'Reversible' : 'Non-Reversible'}
                      </span>
                      {act.reversibility_note && (
                        <p className="text-[11px] text-gray-400 mt-1">{act.reversibility_note}</p>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Real-Time Deployment Execution & Terminal */}
      {currentStep === 'deploying' && (
        <div className="card space-y-4">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-white flex items-center gap-2">
              <div className="w-4 h-4 border-2 border-primary-400 border-t-transparent rounded-full animate-spin" />
              Executing Real-Time AWS Changes...
            </h2>
            <span className="text-xs text-primary-400 font-mono font-bold bg-primary-500/10 px-2.5 py-1 rounded-full border border-primary-500/20">
              {effectiveRegion}
            </span>
          </div>

          <div className="rounded-xl border border-dark-700 bg-dark-950 p-4 font-mono text-xs overflow-hidden">
            <div className="flex items-center justify-between pb-2 mb-2 border-b border-dark-800 text-gray-500 text-[11px]">
              <span>aws-remediation-execution.log</span>
              <span>{effectiveRegion} · Live AWS SDK</span>
            </div>
            <div className="space-y-1.5 max-h-56 overflow-y-auto">
              {deployLogs.map((log, idx) => (
                <div key={idx} className="text-gray-300 leading-relaxed font-mono">
                  {log}
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* Success */}
      {currentStep === 'success' && (
        <div className="card bg-gradient-to-br from-green-500/10 via-dark-800 to-dark-900 border-green-500/30 space-y-4">
          <div className="text-center py-4 max-w-xl mx-auto">
            <div className="w-16 h-16 rounded-2xl bg-green-500/20 text-green-400 border border-green-500/30 flex items-center justify-center mx-auto mb-4">
              <CheckCircleIcon className="w-10 h-10" />
            </div>
            <h2 className="text-2xl font-bold text-white mb-2">Deployment Completed!</h2>
            <p className="text-gray-300 text-sm mb-4 leading-relaxed">
              {deployOutcome?.applied?.length || 0} change(s) applied in AWS
              {deployOutcome?.skipped?.length ? ` · ${deployOutcome.skipped.length} manual/IaC item(s) skipped` : ''}.
            </p>
            <div className="flex flex-wrap items-center justify-center gap-3">
              <button onClick={() => navigate('/your-arch')} className="btn-primary flex items-center gap-2 px-5 py-2.5">
                <span>View Updated Architecture</span>
                <span className="text-xs">→</span>
              </button>
              <button onClick={handleRollback} disabled={isLoading} className="btn-danger flex items-center gap-2 px-4 py-2.5">
                <ArrowPathIcon className="w-4 h-4" />
                {isLoading ? 'Rolling back…' : 'Rollback / Revert Changes'}
              </button>
            </div>
          </div>

          {deployLogs.length > 0 && (
            <div className="rounded-xl border border-dark-700 bg-dark-950 p-4 font-mono text-xs space-y-1 max-h-48 overflow-y-auto">
              {deployLogs.map((log, idx) => (
                <div key={idx} className="text-gray-300">{log}</div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Failed */}
      {currentStep === 'failed' && (
        <div className="card bg-red-500/5 border-red-500/30 space-y-4">
          <div className="text-center py-4">
            <XCircleIcon className="w-14 h-14 text-red-400 mx-auto mb-3" />
            <h2 className="text-xl font-bold text-white mb-1">Deployment Encountered Errors</h2>
            <p className="text-gray-400 text-sm mb-4">
              Review the exact AWS error output below. You can revert applied changes using Rollback.
            </p>
            <button onClick={handleRollback} disabled={isLoading} className="btn-danger flex items-center gap-2 mx-auto">
              <ArrowPathIcon className="w-5 h-5" />
              {isLoading ? 'Executing Rollback…' : 'Rollback / Revert Changes'}
            </button>
          </div>

          {deployLogs.length > 0 && (
            <div className="rounded-xl border border-red-500/20 bg-dark-950 p-4 font-mono text-xs space-y-1 max-h-56 overflow-y-auto">
              {deployLogs.map((log, idx) => (
                <div key={idx} className={log.includes('[ERROR]') ? 'text-red-400' : 'text-gray-300'}>{log}</div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Rollback Outcome */}
      {rollbackOutcome && (
        <div className="card border-dark-700 space-y-3">
          <h3 className="text-base font-semibold text-white">Rollback Results</h3>
          <div className="space-y-2">
            {rollbackOutcome.rollback_results.map((rb, idx) => (
              <div key={idx} className="p-3 bg-dark-900 rounded-lg border border-dark-700 flex items-start justify-between gap-3 text-xs">
                <div>
                  <p className="text-white font-mono">
                    {rb.resource_id} {rb.region ? `(${rb.region})` : ''}
                  </p>
                  <p className="text-gray-400 mt-0.5">{rb.rollback_instruction || rb.error}</p>
                </div>
                <span className={`badge ${rb.rollback_status === 'reverted' ? 'badge-low' : rb.rollback_status === 'error' ? 'badge-critical' : 'bg-amber-500/20 text-amber-300'}`}>
                  {rb.rollback_status}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
