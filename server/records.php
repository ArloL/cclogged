<?php
// Usage records per account: POST stores, GET hands back new ones.
// Contract: docs/superpowers/specs/2026-12-23-cclogged-design.md, "Server"
declare(strict_types=1);

const MAX_LINE = 4096;
const MAX_LINES = 500;
const MAX_BODY = 1024 * 1024;
const PAGE = 1000;
const ATTEMPTS = 5;

final class Refusal extends Exception
{
}

function answer(int $status, ?array $body = null): void
{
    http_response_code($status);
    header('Cache-Control: no-store');
    if ($body === null) {
        return;
    }
    header('Content-Type: application/json');
    $json = json_encode($body, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    header('Vary: Accept-Encoding');
    if (stripos($_SERVER['HTTP_ACCEPT_ENCODING'] ?? '', 'gzip') !== false) {
        ini_set('zlib.output_compression', '0');
        header('Content-Encoding: gzip');
        $json = gzencode($json);
    }
    echo $json;
}

function token_entry(array $tokens): ?array
{
    $header = $_SERVER['HTTP_AUTHORIZATION'] ?? $_SERVER['REDIRECT_HTTP_AUTHORIZATION'] ?? '';
    if (!preg_match('/^Bearer +(\S+)$/Di', $header, $match)) {
        return null;
    }
    $hash = hash('sha256', $match[1]);
    foreach ($tokens as $entry) {
        if (hash_equals($entry['hash'], $hash)) {
            return $entry;
        }
    }
    return null;
}

function connect(array $config): PDO
{
    return new PDO($config['dsn'], $config['user'] ?? null, $config['password'] ?? null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        PDO::ATTR_EMULATE_PREPARES => false,
    ]);
}

// Strings are bound as binary, so MySQL doesn't read hashes as text
function query(PDO $db, string $sql, array $values): PDOStatement
{
    $statement = $db->prepare($sql);
    foreach ($values as $i => $value) {
        [$value, $type] = is_array($value) ? [$value[0], PDO::PARAM_LOB]
            : [$value, is_int($value) ? PDO::PARAM_INT : PDO::PARAM_STR];
        $statement->bindValue($i + 1, $value, $type);
    }
    $statement->execute();
    return $statement;
}

function body(): string
{
    $body = file_get_contents('php://input', false, null, 0, MAX_BODY + 1);
    if ((int) ($_SERVER['CONTENT_LENGTH'] ?? 0) > MAX_BODY || strlen($body) > MAX_BODY) {
        throw new Refusal('too large', 413);
    }
    $encoding = strtolower($_SERVER['HTTP_CONTENT_ENCODING'] ?? '');
    if ($encoding === 'gzip') {
        $body = unpack_gzip($body);
    } elseif ($encoding !== '' && $encoding !== 'identity') {
        throw new Refusal('encoding', 400);
    }
    if ($body === '') {
        throw new Refusal('empty', 400);
    }
    return $body;
}

function unpack_gzip(string $packed): string
{
    $context = inflate_init(ZLIB_ENCODING_GZIP);
    $body = '';
    // 1 KB unpacks to about 1 MB at most
    foreach (str_split($packed, 1024) as $chunk) {
        $part = @inflate_add($context, $chunk);
        if ($part === false) {
            throw new Refusal('gzip', 400);
        }
        $body .= $part;
        if (strlen($body) > MAX_BODY) {
            throw new Refusal('too large', 413);
        }
        if (inflate_get_status($context) === ZLIB_STREAM_END) {
            break;
        }
    }
    // Cut short, or followed by data that would be lost
    if (inflate_get_status($context) !== ZLIB_STREAM_END || inflate_get_read_len($context) !== strlen($packed)) {
        throw new Refusal('gzip', 400);
    }
    return $body;
}

/** The record's time and kind, or null if the line isn't valid. */
function parse(string $line): ?array
{
    $record = strlen($line) <= MAX_LINE ? json_decode($line) : null;
    if (!$record instanceof stdClass
        || ($record->v ?? null) !== 1
        || !is_string($record->kind ?? null)
        // Any kind, so that a new one needs no deploy; the column holds 8 characters
        || !preg_match('/^[a-z]{1,8}$/D', $record->kind)
        || !is_string($record->ts ?? null)
        || property_exists($record, 'project')
        || property_exists($record, 'branch')) {
        return null;
    }
    $format = '!Y-m-d\TH:i:s\Z';
    $time = DateTimeImmutable::createFromFormat($format, $record->ts, new DateTimeZone('UTC'));
    // PHP turns 30 February into 2 March
    if ($time === false || $time->format(substr($format, 1)) !== $record->ts) {
        return null;
    }
    return ['ts' => $time->getTimestamp(), 'kind' => $record->kind];
}

function store(PDO $db, array $entry, string $body): array
{
    if (str_ends_with($body, "\n")) {
        $body = substr($body, 0, -1);
    }
    if (substr_count($body, "\n") >= MAX_LINES) {
        throw new Refusal('too many lines', 413);
    }
    $records = [];
    $rejected = [];
    $valid = 0;
    foreach (explode("\n", $body) as $i => $line) {
        $record = parse($line);
        if ($record === null) {
            $rejected[] = $i + 1;
            continue;
        }
        $valid++;
        $records[bin2hex(hash('sha256', $line, true))] = $record + ['line' => $line];
    }
    $added = $records ? insert_new($db, $entry, $records) : 0;
    return ['added' => $added, 'known' => $valid - $added, 'rejected' => $rejected];
}

function insert_new(PDO $db, array $entry, array $records): int
{
    for ($attempt = 1; ; $attempt++) {
        try {
            create_account($db, $entry['account']);
            $db->beginTransaction();
            $added = insert_locked($db, $entry, $records);
            $db->commit();
            return $added;
        } catch (PDOException $e) {
            if ($db->inTransaction()) {
                $db->rollBack();
            }
            // Deadlock, or a row that another request inserted first
            if ($attempt === ATTEMPTS || !in_array((string) $e->getCode(), ['40001', '23000'], true)) {
                throw $e;
            }
            usleep(random_int(5_000, 50_000) * $attempt);
        }
    }
}

// Outside the transaction: inside, first writers deadlock on the missing row, or read known hashes from before the lock
function create_account(PDO $db, string $account): void
{
    if (!query($db, 'SELECT version FROM cclogged_accounts WHERE name = ?', [$account])->fetchAll()) {
        query($db, 'INSERT INTO cclogged_accounts (name, version) VALUES (?, 0)', [$account]);
    }
}

function insert_locked(PDO $db, array $entry, array $records): int
{
    $account = $entry['account'];
    $lock = $db->getAttribute(PDO::ATTR_DRIVER_NAME) === 'mysql' ? ' FOR UPDATE' : '';
    $version = (int) query($db, 'SELECT version FROM cclogged_accounts WHERE name = ?' . $lock, [$account])->fetchAll()[0]['version'];

    $hashes = array_map(fn($hash) => [hex2bin((string) $hash)], array_keys($records));
    $marks = implode(', ', array_fill(0, count($hashes), '?'));
    $known = query($db, "SELECT hash FROM cclogged_records WHERE account = ? AND hash IN ($marks)", [$account, ...$hashes]);
    foreach ($known->fetchAll() as $row) {
        unset($records[bin2hex($row['hash'])]);
    }
    if (!$records) {
        return 0;
    }

    $values = [];
    foreach ($records as $hash => $record) {
        array_push($values, $account, ++$version, $entry['source'], [hex2bin((string) $hash)],
            $record['ts'], $record['kind'], [$record['line']]);
    }
    $rows = implode(', ', array_fill(0, count($records), '(?, ?, ?, ?, ?, ?, ?)'));
    query($db, "INSERT INTO cclogged_records (account, version, source, hash, ts, kind, line) VALUES $rows", $values);
    query($db, 'UPDATE cclogged_accounts SET version = ? WHERE name = ?', [$version, $account]);
    return count($records);
}

// Only the deploy's own token carries a schema, as nothing but PHP reaches the database
function create_tables(PDO $db, string $schema): void
{
    foreach (array_filter(array_map('trim', explode(';', $schema))) as $statement) {
        $db->exec($statement);
    }
}

function parameter(string $name): int
{
    $value = $_GET[$name] ?? '0';
    if (!is_string($value) || !preg_match('/^\d{1,18}$/D', $value)) {
        throw new Refusal($name, 400);
    }
    return (int) $value;
}

function read_page(PDO $db, string $account, int $since, int $from): array
{
    // First, and as the upper bound: records written meanwhile wait for the next request
    $version = (int) (query($db, 'SELECT version FROM cclogged_accounts WHERE name = ?', [$account])->fetchAll()[0]['version'] ?? 0);
    $rows = query($db, 'SELECT version, source, line FROM cclogged_records'
        . ' WHERE account = ? AND version > ? AND version <= ? AND ts >= ? ORDER BY version LIMIT ' . (PAGE + 1),
        [$account, $since, $version, $from])->fetchAll();
    $more = count($rows) > PAGE;
    $rows = array_slice($rows, 0, PAGE);
    return [
        'records' => array_map(fn($row) => ['source' => $row['source'], 'line' => $row['line']], $rows),
        'cursor' => $more ? (int) $rows[PAGE - 1]['version'] : $version,
        'more' => $more,
    ];
}

ini_set('display_errors', '0');
try {
    $config = require getenv('CCLOGGED_CONFIG') ?: __DIR__ . '/config.php';
    $entry = token_entry($config['tokens']);
    if ($entry === null) {
        header('WWW-Authenticate: Bearer');
        answer(401);
    } elseif ($_SERVER['REQUEST_METHOD'] === 'POST') {
        $body = body();
        answer(200, store(connect($config), $entry, $body));
    } elseif ($_SERVER['REQUEST_METHOD'] === 'GET') {
        $since = parameter('since');
        $from = parameter('from');
        $db = connect($config);
        if (isset($entry['schema'])) {
            create_tables($db, $entry['schema']);
        }
        answer(200, read_page($db, $entry['account'], $since, $from));
    } else {
        header('Allow: GET, POST');
        answer(405, ['error' => 'method']);
    }
} catch (Refusal $e) {
    answer($e->getCode(), ['error' => $e->getMessage()]);
} catch (Throwable $e) {
    // Not the message: it can name the database's host and user
    error_log('records.php: ' . get_class($e) . ' ' . $e->getCode() . ' in line ' . $e->getLine());
    answer(500, ['error' => 'server']);
}
