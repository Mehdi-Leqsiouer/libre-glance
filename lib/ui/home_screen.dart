import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../models/glucose.dart';
import '../models/thresholds.dart';
import '../models/alerts.dart';
import '../services/alert_engine.dart';
import '../services/alert_service.dart';
import '../services/error_log.dart';
import '../services/history_store.dart';
import '../services/live_activity_manager.dart';
import '../services/librelinkup_service.dart';
import '../services/notification_service.dart';
import '../services/push_registration.dart';
import '../services/storage_service.dart';
import 'alerts_screen.dart';
import 'stats_screen.dart';
import '../widgets/glucose_card.dart';
import '../widgets/glucose_chart.dart';

class HomeScreen extends StatefulWidget {
  const HomeScreen({
    super.key,
    required this.service,
    required this.storage,
    required this.liveActivity,
    required this.registrar,
    required this.onLogout,
  });
  final LibreLinkUpService service;
  final StorageService storage;
  final LiveActivityManager liveActivity;
  final PushRegistrar registrar;
  final VoidCallback onLogout;

  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> with WidgetsBindingObserver {
  static const _window = Duration(hours: 4);

  Connection? _patient;
  GlucoseGraph? _graph;
  Thresholds _thresholds = const Thresholds();
  bool _liveOn = false;
  bool _autoRestart = true;
  bool _loading = true;
  String? _error;
  Timer? _timer;
  final HistoryStore _history = HistoryStore();
  AlertSettings _alertSettings = const AlertSettings();
  DateTime? _sensorStart;
  late final AlertService _alerts = AlertService(
    widget.storage,
    NotificationService.instance.show,
  );

  GlucoseMeasurement? get _current => _graph?.current ?? _patient?.current;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _init();
    // Foreground polling; background refresh comes with step 3.
    _timer = Timer.periodic(const Duration(minutes: 1), (_) => _refresh());
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _timer?.cancel();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state != AppLifecycleState.resumed) return;
    // Heals a registration that failed while offline.
    unawaited(widget.registrar.resyncIfFailed());
    _refresh();
  }

  Future<void> _init() async {
    _thresholds = await widget.storage.readThresholds();
    _liveOn = await widget.storage.readLiveActivity();
    _autoRestart = await widget.storage.readAutoRestart();
    // Idempotent: re-registers the stored activity token (e.g. after a server reset).
    unawaited(widget.registrar.sync());
    await _refresh();
  }

  Future<void> _refresh() async {
    try {
      // Multi-profile picker: first connection for now.
      _patient ??= await widget.service.firstConnection();
      _graph = await widget.service.getGraph(_patient!.patientId);
      _error = null;
      final m = _current;
      // Alerts first: they matter more than the Live Activity refresh.
      _sensorStart = _graph!.sensorActivatedAt;
      _alertSettings = await widget.storage.readAlertSettings();
      if (m != null) {
        await _alerts.check(
          m,
          _thresholds,
          _patient!.name,
          sensorStart: _sensorStart,
          libre: _graph!.alarms,
        );
      }
      if (_liveOn && m != null) {
        await widget.liveActivity.update(m, _shown, _patient!.name);
        // Reopening the app recreates an ended activity: re-arm the reminder.
        await widget.storage.saveFlag(endedReminderFlag, false);
      }
      await _history.add([..._graph!.history, ?m]);
    } catch (e, s) {
      await logError(e, s, 'home.refresh');
      // Errors too (TypeError, StateError): the screen must never die on bad data.
      _error = '$e';
    }
    if (mounted) setState(() => _loading = false);
  }

  /// The thresholds in force: the user's own, or LibreLink's when chosen.
  Thresholds get _shown =>
      effectiveAlerts(_thresholds, _alertSettings, _graph?.alarms).thresholds;

  Widget _warmupCard(Duration left) => Card(
    child: Padding(
      padding: const EdgeInsets.all(24),
      child: Text(
        'Capteur en préchauffage : première mesure dans '
        '${left.inMinutes + 1} min.',
        textAlign: TextAlign.center,
      ),
    ),
  );

  Widget _sensorLine() {
    final left = sensorTimeLeft(_sensorStart, _alertSettings, DateTime.now())!;
    return Padding(
      padding: const EdgeInsets.only(top: 4),
      child: Text(
        left.isNegative
            ? 'Capteur expiré'
            : 'Capteur : ${left.inDays} j ${left.inHours % 24} h restants',
        textAlign: TextAlign.center,
        style: Theme.of(context).textTheme.bodySmall,
      ),
    );
  }

  Future<void> _toggleLive(bool on) async {
    final m = _current;
    setState(() => _liveOn = on);
    await widget.storage.saveLiveActivity(on);
    if (on && m != null) {
      await widget.liveActivity.start(m, _shown, _patient?.name ?? '');
    } else {
      await widget.liveActivity.stop();
      await widget.registrar.unregister();
    }
  }

  Future<void> _toggleAutoRestart(bool on) async {
    setState(() => _autoRestart = on);
    await widget.storage.saveAutoRestart(on);
    await widget.registrar.sync();
  }

  Future<void> _setThresholds(Thresholds t) async {
    setState(() => _thresholds = t);
    await widget.storage.saveThresholds(t);
    await widget.registrar.sync();
    final m = _current;
    if (_liveOn && m != null) {
      await widget.liveActivity.update(m, _shown, _patient?.name ?? '');
    }
  }

  Future<void> _logout({bool deleteData = false}) async {
    await widget.liveActivity.stop();
    deleteData
        ? await widget.registrar.deleteAccount()
        : await widget.registrar.leave();
    await widget.storage.clearCredentials();
    widget.onLogout();
  }

  Future<void> _confirmDeleteData() async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Supprimer mes données ?'),
        content: const Text(
          'Efface du serveur ta session LibreLinkUp et tous tes appareils, '
          'puis te déconnecte.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Annuler'),
          ),
          TextButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('Supprimer'),
          ),
        ],
      ),
    );
    if (confirmed == true) await _logout(deleteData: true);
  }

  @override
  Widget build(BuildContext context) {
    final m = _current;
    return Scaffold(
      appBar: AppBar(
        title: Text(
          _patient?.name.isNotEmpty == true ? _patient!.name : 'LibreGlance',
        ),
        actions: [
          IconButton(
            tooltip: 'Statistiques',
            icon: const Icon(Icons.bar_chart),
            onPressed: () => Navigator.of(context).push(
              MaterialPageRoute<void>(
                builder: (_) => StatsScreen(
                  history: _history,
                  thresholds: _shown,
                  service: widget.service,
                  patientId: _patient?.patientId,
                ),
              ),
            ),
          ),
          IconButton(
            tooltip: 'Alertes',
            icon: const Icon(Icons.notifications_active_outlined),
            onPressed: () => Navigator.of(context)
                .push(
                  MaterialPageRoute<void>(
                    builder: (_) => AlertsScreen(
                      storage: widget.storage,
                      registrar: widget.registrar,
                      libre: _graph?.alarms,
                    ),
                  ),
                )
                .then((_) => _refresh()),
          ),
        ],
      ),
      body: _loading
          ? const Center(child: CircularProgressIndicator())
          : ListView(
              padding: const EdgeInsets.all(16),
              children: [
                if (_error != null)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Text(
                      _error!,
                      style: TextStyle(
                        color: Theme.of(context).colorScheme.error,
                      ),
                    ),
                  ),
                if (m != null) GlucoseCard(m: m, thresholds: _shown),
                if (m == null && _graph?.warmupLeft() != null)
                  _warmupCard(_graph!.warmupLeft()!),
                if (_sensorStart != null) _sensorLine(),
                SwitchListTile(
                  title: const Text('Afficher dans la Dynamic Island'),
                  value: _liveOn,
                  onChanged: _toggleLive,
                ),
                if (_liveOn)
                  SwitchListTile(
                    title: const Text('Relancer automatiquement'),
                    subtitle: const Text(
                      "Le serveur la redémarre quand iOS l'arrête (limite de 8 h)",
                    ),
                    value: _autoRestart,
                    onChanged: _toggleAutoRestart,
                  ),
                if (_graph != null)
                  GlucoseChart(
                    points: _graph!.last(_window),
                    thresholds: _shown,
                  ),
                const SizedBox(height: 8),
                if (_alertSettings.useLibreThresholds && _graph?.alarms != null)
                  Text(
                    'Seuils LibreLink : ${_shown.min} - ${_shown.max} mg/dL '
                    '(modifiable dans Alertes)',
                    textAlign: TextAlign.center,
                    style: Theme.of(context).textTheme.bodySmall,
                  )
                else
                  _ThresholdRow(
                    thresholds: _thresholds,
                    onChanged: _setThresholds,
                  ),
                const SizedBox(height: 16),
                FilledButton.icon(
                  onPressed: _refresh,
                  icon: const Icon(Icons.refresh),
                  label: const Text('Rafraîchir maintenant'),
                ),
                TextButton(
                  onPressed: _logout,
                  child: const Text('Déconnexion'),
                ),
                TextButton(
                  onPressed: _confirmDeleteData,
                  child: const Text('Supprimer mes données'),
                ),
              ],
            ),
    );
  }
}

class _ThresholdRow extends StatelessWidget {
  const _ThresholdRow({required this.thresholds, required this.onChanged});
  final Thresholds thresholds;
  final ValueChanged<Thresholds> onChanged;

  Widget _stepper(String label, int value, ValueChanged<int> set) => Expanded(
    child: Row(
      mainAxisAlignment: MainAxisAlignment.center,
      children: [
        IconButton(
          onPressed: () => set(value - 5),
          icon: const Icon(Icons.remove),
        ),
        Text('$label $value'),
        IconButton(
          onPressed: () => set(value + 5),
          icon: const Icon(Icons.add),
        ),
      ],
    ),
  );

  @override
  Widget build(BuildContext context) => Row(
    children: [
      _stepper('Min', thresholds.min, (v) {
        {
          onChanged(Thresholds(min: v, max: thresholds.max));
        }
        onChanged(Thresholds(min: v, max: thresholds.max));
      }),
      _stepper('Max', thresholds.max, (v) {
        if (v <= 400 && v > thresholds.min) {
          onChanged(Thresholds(min: thresholds.min, max: v));
        }
      }),
    ],
  );
}
