const { createApp, ref, reactive, onMounted } = Vue;

createApp({
  setup() {
    const me = ref(null);
    const tab = ref('datasets');
    const error = ref('');
    const notice = ref('');
    const busy = ref(false);
    const mode = ref('login');

    const auth = reactive({ login: '', password: '' });
    const devices = ref([]);
    const datasets = ref([]);
    const calibrations = ref([]);
    const users = ref([]);
    const deviceSearch = ref('');
    const historyDevice = ref('');
    const selectedResults = ref([]);
    let calibrationRequest = 0;

    const uploadForm = reactive({ device_id: '', comment: '', captured_on: '', file: null });
    const photoForm = reactive({ device_id: '', fps: 10, comment: '', files: [] });
    const deviceForm = reactive({ name: '', serial: '', description: '' });
    const calForm = reactive({
      dataset_id: null,
      camera_model: 'pinhole-radtan',
      target_type: 'checkerboard',
      cols: 8,
      rows: 6,
      size_m: 0.03,
    });
    const calDataset = ref(null);

    const statusLabel = {
      queued: 'в очереди',
      running: 'выполняется',
      done: 'готово',
      error: 'ошибка',
      canceled: 'отменено',
      pending: 'ожидает',
      active: 'активен',
      blocked: 'заблокирован',
    };

    async function api(path, options = {}) {
      const headers = {};
      if (options.body && !(options.body instanceof FormData)) {
        headers['Content-Type'] = 'application/json';
      }
      const response = await fetch(path, {
        credentials: 'same-origin',
        ...options,
        headers: { ...headers, ...(options.headers || {}) },
      });
      const contentType = response.headers.get('content-type') || '';
      const data = contentType.includes('json') ? await response.json() : null;
      if (response.status === 401) me.value = null;
      if (!response.ok) throw new Error((data && data.detail) || response.statusText);
      return data;
    }

    async function call(fn) {
      busy.value = true;
      error.value = '';
      try {
        await fn();
      } catch (exc) {
        error.value = exc.message || String(exc);
      } finally {
        busy.value = false;
      }
    }

    async function loadDevices() {
      devices.value = await api('/api/devices');
    }

    async function loadDatasets() {
      datasets.value = await api('/api/datasets');
    }

    async function loadCalibrations() {
      const request = ++calibrationRequest;
      const query = historyDevice.value ? '?device_id=' + historyDevice.value : '';
      const rows = await api('/api/calibrations' + query);
      if (request !== calibrationRequest || !me.value) return;
      calibrations.value = rows;
      const available = new Set(rows.filter(c => c.status === 'done' && c.has_yaml).map(c => c.id));
      selectedResults.value = selectedResults.value.filter(id => available.has(id));
    }

    function matchingDevices() {
      const search = deviceSearch.value.trim().toLowerCase();
      return devices.value.filter(device =>
        device.name.toLowerCase().includes(search) || device.serial.toLowerCase().includes(search)
      );
    }

    async function showHistory(deviceId) {
      historyDevice.value = deviceId;
      selectedResults.value = [];
      calibrations.value = [];
      tab.value = 'calibrations';
      await call(loadCalibrations);
    }

    async function loadUsers() {
      if (me.value && me.value.role === 'admin') {
        users.value = await api('/api/users');
      }
    }

    async function loadAll() {
      await Promise.all([loadDevices(), loadDatasets(), loadCalibrations(), loadUsers()]);
    }

    async function submitAuth() {
      await call(async () => {
        const endpoint = mode.value === 'login' ? '/api/login' : '/api/register';
        const result = await api(endpoint, { method: 'POST', body: JSON.stringify(auth) });
        auth.password = '';
        if (result.status === 'pending') {
          mode.value = 'login';
          notice.value = 'Заявка отправлена. Администратор должен подтвердить аккаунт.';
          return;
        }
        me.value = result;
        notice.value = '';
        await loadAll();
      });
    }

    async function logout() {
      await call(async () => {
        await api('/api/logout', { method: 'POST' });
        me.value = null;
        devices.value = [];
        datasets.value = [];
        calibrations.value = [];
        users.value = [];
        historyDevice.value = '';
        selectedResults.value = [];
        deviceSearch.value = '';
        notice.value = '';
      });
    }

    async function upload() {
      if (!uploadForm.file) {
        error.value = 'Выберите .bag файл';
        return;
      }
      await call(async () => {
        const form = new FormData();
        form.append('file', uploadForm.file);
        form.append('device_id', uploadForm.device_id);
        form.append('comment', uploadForm.comment);
        if (uploadForm.captured_on) form.append('captured_on', uploadForm.captured_on);
        await api('/api/datasets', { method: 'POST', body: form });
        uploadForm.file = null;
        uploadForm.comment = '';
        uploadForm.captured_on = '';
        const input = document.getElementById('bagfile');
        if (input) input.value = '';
        await loadDatasets();
      });
    }

    async function uploadPhotos() {
      if (!photoForm.files.length) {
        error.value = 'Выберите фотографии';
        return;
      }
      await call(async () => {
        const form = new FormData();
        for (const file of photoForm.files) form.append('files', file);
        form.append('device_id', photoForm.device_id);
        form.append('fps', photoForm.fps);
        form.append('comment', photoForm.comment);
        if (photoForm.captured_on) form.append('captured_on', photoForm.captured_on);
        const dataset = await api('/api/datasets/from_photos', { method: 'POST', body: form });
        notice.value = 'Датасет ' + dataset.filename + ' создан: ' + dataset.frames + ' кадров';
        photoForm.files = [];
        photoForm.comment = '';
        photoForm.captured_on = '';
        const input = document.getElementById('photos');
        if (input) input.value = '';
        tab.value = 'datasets';
        await loadDatasets();
      });
    }

    async function createDevice() {
      await call(async () => {
        await api('/api/devices', { method: 'POST', body: JSON.stringify(deviceForm) });
        deviceForm.name = '';
        deviceForm.serial = '';
        deviceForm.description = '';
        await loadDevices();
      });
    }

    function startCal(dataset) {
      calDataset.value = dataset;
      calForm.dataset_id = dataset.id;
      setTargetDefaults();
    }

    function setTargetDefaults() {
      if (calForm.target_type === 'aprilgrid') {
        calForm.cols = 6;
        calForm.rows = 6;
        calForm.size_m = 0.088;
      } else if (calForm.target_type === 'circlegrid') {
        calForm.cols = 4;
        calForm.rows = 11;
        calForm.size_m = 0.04;
      } else {
        calForm.cols = 8;
        calForm.rows = 6;
        calForm.size_m = 0.03;
      }
    }

    async function runCal() {
      await call(async () => {
        await api('/api/calibrations', { method: 'POST', body: JSON.stringify(calForm) });
        calDataset.value = null;
        tab.value = 'calibrations';
        historyDevice.value = calForm.dataset_id
          ? datasets.value.find(d => d.id === calForm.dataset_id)?.device_id || ''
          : '';
        selectedResults.value = [];
        await loadCalibrations();
      });
    }

    async function cancelCal(calibration) {
      await call(async () => {
        await api('/api/calibrations/' + calibration.id + '/cancel', { method: 'POST' });
        await loadCalibrations();
      });
    }

    async function retryCal(calibration) {
      await call(async () => {
        await api('/api/calibrations/' + calibration.id + '/retry', { method: 'POST' });
        await loadCalibrations();
      });
    }

    async function removeDataset(dataset) {
      if (!confirm('Удалить датасет «' + dataset.filename + '» и его калибровки?')) return;
      await call(async () => {
        await api('/api/datasets/' + dataset.id, { method: 'DELETE' });
        await loadDatasets();
        await loadCalibrations();
      });
    }

    async function setUserStatus(user, status) {
      await call(async () => {
        await api('/api/users/' + user.id + '/status', { method: 'POST', body: JSON.stringify({ status }) });
        await loadUsers();
      });
    }

    async function removeUser(user) {
      if (!confirm('Удалить пользователя ' + user.email + '?')) return;
      await call(async () => {
        await api('/api/users/' + user.id, { method: 'DELETE' });
        await loadUsers();
      });
    }

    function canDelete(owner) {
      return me.value && (me.value.role === 'admin' || owner === me.value.login);
    }

    function fmtDate(value) {
      if (!value) return '—';
      return new Date(value).toLocaleString('ru-RU');
    }

    function fmtSize(bytes) {
      if (!bytes) return '0';
      return (bytes / (1024 * 1024)).toFixed(1) + ' МБ';
    }

    function targetLabel(calibration) {
      const name = calibration.target_type === 'aprilgrid' ? 'AprilGrid' : calibration.target_type === 'circlegrid' ? 'Сетка' : 'Шахматка';
      return name + ' ' + calibration.cols + '×' + calibration.rows + ', ' + calibration.size_m + ' м';
    }

    onMounted(async () => {
      try {
        me.value = await api('/api/me');
        await loadAll();
      } catch (exc) {
        me.value = null;
      }
      setInterval(async () => {
        if (!me.value) return;
        try {
          await loadCalibrations();
        } catch (exc) {}
      }, 3000);
    });

    return {
      me, tab, error, notice, busy, mode, auth,
      devices, datasets, calibrations, users,
      uploadForm, deviceForm, calForm, calDataset,
      photoForm,
      statusLabel,
      deviceSearch, historyDevice, selectedResults, matchingDevices, showHistory,
      submitAuth, logout, upload, uploadPhotos, createDevice,
      startCal, setTargetDefaults, runCal, cancelCal, retryCal,
      removeDataset, removeUser, setUserStatus, canDelete,
      fmtDate, fmtSize, targetLabel,
    };
  },
}).mount('#app');
