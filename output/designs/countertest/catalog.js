let counterMode = location.hash !== '#debug';
const modes = document.querySelector('.training-mode');

const catalog = fetch('/catalog').then(response => response.json());

async function updateCatalog() {
    const [lists, state] = await Promise.all([catalog, fetch('/state').then(r => r.json())]);
    visibleProblems = counterMode ? lists.tasks : lists.debug;
    const history = counterMode ? state.history : [];
    solvedMap = Object.fromEntries(history.filter(row => row.accepted).map(row => [row.id, true]));
    const solved = visibleProblems.filter(task => isTaskSolved(task.id));
    userMetrics = {
        attempts: history.length, solved: solved.length,
        accuracy: history.length ? Math.round(100 * solved.length / history.length) : 0,
        exp: solved.reduce((total, task) => total + taskExp(task), 0)
    };
    document.querySelector('#languageFilter option[value="python"]').disabled = counterMode;
    renderTopMetrics();
    syncDifficultyFilter();
    renderTaskList();
}

modes.addEventListener('change', event => {
    counterMode = event.target.value === 'counterexample';
    window.history.replaceState(null, '', counterMode ? '#counterexamples' : '#debug');
    document.querySelector('#searchInput').value = '';
    document.querySelector('#languageFilter').value = '';
    document.querySelector('#difficultyFilter').value = '';
    updateCatalog();
});
bindFilters();
window.addEventListener('pageshow', updateCatalog);
