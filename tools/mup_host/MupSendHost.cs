// ==========================================================================
//  MupSendHost.cs
//  Unified MUP host: CFD compute + WRA (synthesis) compute + result file fetch.
//
//  Design notes (see README.md for the full contract):
//   * Every parameter comes from environment variables. Nothing about a
//     server, an account, a password or a path is hard coded in this file.
//   * The host is a *reflection* host: it loads the MUP assemblies from the
//     install directory at runtime, so it does not need compile time
//     references to MUP and it can be rebuilt with the .NET 4.0 compiler.
//   * The host never writes to the MUP database. The only SQL it issues are
//     SELECT statements used for fail-closed pre-flight checks.
//   * kind=fetch only reads: it asks the vault-backed MTDFileObject to pull
//     each requested file into the local MUP cache, then copies those bytes
//     to a caller-owned directory. It never touches compute objects and never
//     sends anything to the HPC.
//   * "Add" is called exactly once per run. The keep alive loop stops as
//     soon as a terminal status is observed (this is the fix for the old
//     intranet host that kept polling for 240 minutes after the CFD had
//     already reported FinalStatus=Failed and still returned rc=0).
//
//  Build: tools\mup_host\build_host.bat   (csc 4.0, C# 5 syntax only)
// ==========================================================================

using System;
using System.Collections.Generic;
using System.Data;
using System.Data.SqlClient;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Linq.Expressions;
using System.Net;
using System.Reflection;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace MupSendHost
{
    internal static class ExitCodes
    {
        public const int Success = 0;
        public const int RuntimeError = 1;
        public const int ConfigError = 2;
        public const int AddReturnedNull = 3;
        public const int AddThrew = 4;
        public const int NoSubmit = 5;
        public const int Diag = 6;
        public const int Timeout = 7;
        public const int TerminalFailure = 8;
    }

    internal static class Env
    {
        public static string Get(string name)
        {
            string v = Environment.GetEnvironmentVariable(name);
            if (v == null) return null;
            v = v.Trim();
            if (v.Length == 0) return null;
            return v;
        }

        public static string GetAny(params string[] names)
        {
            for (int i = 0; i < names.Length; i++)
            {
                string v = Get(names[i]);
                if (v != null) return v;
            }
            return null;
        }

        public static bool Flag(string name)
        {
            string v = Get(name);
            if (v == null) return false;
            v = v.ToLowerInvariant();
            return v == "1" || v == "true" || v == "yes" || v == "on";
        }

        public static int Int(string name, int fallback, int minimum)
        {
            string v = Get(name);
            int parsed;
            if (v == null) return fallback;
            if (!Int32.TryParse(v, NumberStyles.Integer, CultureInfo.InvariantCulture, out parsed)) return fallback;
            if (parsed < minimum) return minimum;
            return parsed;
        }
    }

    internal static class Json
    {
        public static string Str(string s)
        {
            if (s == null) return "null";
            StringBuilder sb = new StringBuilder();
            sb.Append('"');
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                if (c == '"') sb.Append("\\\"");
                else if (c == '\\') sb.Append("\\\\");
                else if (c == '\n') sb.Append("\\n");
                else if (c == '\r') sb.Append("\\r");
                else if (c == '\t') sb.Append("\\t");
                else if (c == '\b') sb.Append("\\b");
                else if (c == '\f') sb.Append("\\f");
                else if (c < 0x20) sb.Append("\\u").Append(((int)c).ToString("x4", CultureInfo.InvariantCulture));
                else sb.Append(c);
            }
            sb.Append('"');
            return sb.ToString();
        }

        public static string Num(long v)
        {
            return v.ToString(CultureInfo.InvariantCulture);
        }

        public static string Bool(bool v)
        {
            return v ? "true" : "false";
        }
    }

    internal static class Redact
    {
        private static readonly Regex PasswordRx = new Regex("(?i)(password|pwd)\\s*=\\s*[^;]*", RegexOptions.Compiled);
        private static readonly Regex UserInfoRx = new Regex("(?<=://)[^/@]*@", RegexOptions.Compiled);

        public static string Text(string text)
        {
            if (text == null) return null;
            string result = PasswordRx.Replace(text, "$1=<REDACTED>");
            return UserInfoRx.Replace(result, "<REDACTED>@");
        }

        public static string ConnectionString(string cs)
        {
            return Text(cs);
        }

        public static string VaultUri(string uri)
        {
            if (uri == null) return null;
            return UserInfoRx.Replace(uri, "<REDACTED>@");
        }

        public static string Secret()
        {
            return "<REDACTED>";
        }
    }

    internal sealed class EventWriter
    {
        private readonly object _lock = new object();
        private StreamWriter _file;

        public EventWriter(string path)
        {
            if (String.IsNullOrEmpty(path)) return;
            try
            {
                string full = Path.GetFullPath(path);
                string dir = Path.GetDirectoryName(full);
                if (!String.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                _file = new StreamWriter(full, true, new UTF8Encoding(false));
            }
            catch (Exception)
            {
                _file = null;
            }
        }

        // True only when the requested JSONL file was really opened. The caller
        // logs an explicit ERROR otherwise (stdout still carries every event).
        public bool FileAvailable { get { return _file != null; } }

        public void Emit(string json)
        {
            // All events pass through the same redaction boundary as the log:
            // exception messages from MUP/FTP can contain a vault URI or a
            // connection-string fragment. See Redact.Text.
            string line = "EVT " + Redact.Text(json);
            lock (_lock)
            {
                try { Console.Out.WriteLine(line); Console.Out.Flush(); } catch (Exception) { }
                if (_file != null)
                {
                    try { _file.WriteLine(line); _file.Flush(); } catch (Exception) { }
                }
            }
        }

        public void Close()
        {
            lock (_lock)
            {
                if (_file == null) return;
                try { _file.Flush(); _file.Close(); } catch (Exception) { }
                _file = null;
            }
        }
    }

    internal sealed class HostLog
    {
        private readonly object _lock = new object();
        private StreamWriter _file;

        public HostLog(string path)
        {
            if (String.IsNullOrEmpty(path)) return;
            try
            {
                string full = Path.GetFullPath(path);
                string dir = Path.GetDirectoryName(full);
                if (!String.IsNullOrEmpty(dir) && !Directory.Exists(dir)) Directory.CreateDirectory(dir);
                _file = new StreamWriter(full, true, new UTF8Encoding(false));
            }
            catch (Exception)
            {
                _file = null;
            }
        }

        public void Line(string message)
        {
            string line = "[" + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture)
                + "] " + Redact.Text(message);
            lock (_lock)
            {
                try { Console.Out.WriteLine(line); Console.Out.Flush(); } catch (Exception) { }
                if (_file != null)
                {
                    try { _file.WriteLine(line); _file.Flush(); } catch (Exception) { }
                }
            }
        }

        public void Close()
        {
            lock (_lock)
            {
                if (_file == null) return;
                try { _file.Flush(); _file.Close(); } catch (Exception) { }
                _file = null;
            }
        }
    }
    internal static class Reflect
    {
        public static Type FindType(List<Type> all, string name)
        {
            for (int i = 0; i < all.Count; i++)
            {
                if (all[i].Name == name || all[i].FullName == name) return all[i];
            }
            return null;
        }

        // Returns the constructed object, or the Exception that prevented it.
        public static object New(Type type, object[] args)
        {
            try
            {
                return Activator.CreateInstance(type, args);
            }
            catch (TargetInvocationException e)
            {
                if (e.InnerException != null) return e.InnerException;
                return e;
            }
            catch (Exception e)
            {
                return e;
            }
        }

        public static object GetProp(object o, string name)
        {
            if (o == null) return null;
            try
            {
                Type t = o.GetType();
                while (t != null && t != typeof(object))
                {
                    PropertyInfo p = t.GetProperty(name, BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
                    if (p != null)
                    {
                        if (p.GetIndexParameters().Length > 0) return null;
                        return p.GetValue(o, null);
                    }
                    t = t.BaseType;
                }
            }
            catch (Exception) { }
            return null;
        }

        public static bool SetProp(object o, string name, object value)
        {
            if (o == null) return false;
            try
            {
                Type t = o.GetType();
                while (t != null && t != typeof(object))
                {
                    PropertyInfo p = t.GetProperty(name, BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
                    if (p != null)
                    {
                        MethodInfo setter = p.GetSetMethod(true);
                        if (setter == null) return false;
                        setter.Invoke(o, new object[] { value });
                        return true;
                    }
                    t = t.BaseType;
                }
            }
            catch (Exception) { }
            return false;
        }

        public static int IntProp(object o, string name)
        {
            object v = GetProp(o, name);
            if (v == null) return -1;
            try { return Convert.ToInt32(v, CultureInfo.InvariantCulture); }
            catch (Exception) { return -1; }
        }

        public static int CountOf(object coll)
        {
            if (coll == null) return -1;
            try
            {
                PropertyInfo p = coll.GetType().GetProperty("Count", BindingFlags.Public | BindingFlags.Instance);
                if (p != null && p.GetIndexParameters().Length == 0)
                {
                    return Convert.ToInt32(p.GetValue(coll, null), CultureInfo.InvariantCulture);
                }
            }
            catch (Exception) { }
            try
            {
                MethodInfo m = coll.GetType().GetMethod("Count", BindingFlags.Public | BindingFlags.Instance, null, Type.EmptyTypes, null);
                if (m != null) return Convert.ToInt32(m.Invoke(coll, null), CultureInfo.InvariantCulture);
            }
            catch (Exception) { }
            return CountEnumerable(coll);
        }

        public static int CountEnumerable(object coll)
        {
            if (coll == null) return -1;
            try
            {
                MethodInfo getEnum = coll.GetType().GetMethod("GetEnumerator", BindingFlags.Public | BindingFlags.Instance, null, Type.EmptyTypes, null);
                if (getEnum == null) return -1;
                object en = getEnum.Invoke(coll, null);
                MethodInfo moveNext = en.GetType().GetMethod("MoveNext", BindingFlags.Public | BindingFlags.Instance, null, Type.EmptyTypes, null);
                PropertyInfo current = en.GetType().GetProperty("Current", BindingFlags.Public | BindingFlags.Instance);
                if (moveNext == null || current == null) return -1;
                int n = 0;
                while ((bool)moveNext.Invoke(en, null))
                {
                    n++;
                    current.GetValue(en, null);
                }
                return n;
            }
            catch (Exception)
            {
                return -1;
            }
        }

        public static List<object> ToList(object coll)
        {
            List<object> result = new List<object>();
            if (coll == null) return result;
            try
            {
                MethodInfo getEnum = coll.GetType().GetMethod("GetEnumerator", BindingFlags.Public | BindingFlags.Instance, null, Type.EmptyTypes, null);
                if (getEnum == null) return result;
                object en = getEnum.Invoke(coll, null);
                MethodInfo moveNext = en.GetType().GetMethod("MoveNext", BindingFlags.Public | BindingFlags.Instance, null, Type.EmptyTypes, null);
                PropertyInfo current = en.GetType().GetProperty("Current", BindingFlags.Public | BindingFlags.Instance);
                if (moveNext == null || current == null) return result;
                while ((bool)moveNext.Invoke(en, null))
                {
                    result.Add(current.GetValue(en, null));
                }
            }
            catch (Exception) { }
            return result;
        }

        public static MethodInfo FindMethod(object o, string name)
        {
            if (o == null) return null;
            Type t = o.GetType();
            while (t != null && t != typeof(object))
            {
                MethodInfo m = t.GetMethod(name, BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance, null, Type.EmptyTypes, null);
                if (m != null) return m;
                t = t.BaseType;
            }
            return null;
        }

        // Overload-aware lookup: Start(bool, TaskPriority) is the only start entry,
        // so the parameterless FindMethod above can never find it.
        public static MethodInfo FindMethodWithParams(object o, string name, int parameterCount)
        {
            if (o == null) return null;
            Type t = o.GetType();
            while (t != null && t != typeof(object))
            {
                MethodInfo[] methods = t.GetMethods(BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
                for (int i = 0; i < methods.Length; i++)
                {
                    if (methods[i].Name == name && methods[i].GetParameters().Length == parameterCount)
                    {
                        return methods[i];
                    }
                }
                t = t.BaseType;
            }
            return null;
        }

        public static string ErrorText(Exception e)
        {
            if (e == null) return "unknown error";
            Exception root = e;
            while (root.InnerException != null) root = root.InnerException;
            string msg = root.Message;
            if (String.IsNullOrEmpty(msg)) msg = root.GetType().FullName;
            return root.GetType().FullName + ": " + msg;
        }

        public static string Flatten(Exception e)
        {
            if (e == null) return "unknown error";
            StringBuilder sb = new StringBuilder();
            Exception cur = e;
            int depth = 0;
            while (cur != null && depth < 8)
            {
                if (depth > 0) sb.Append(" <- ");
                sb.Append(cur.GetType().FullName).Append(": ").Append(cur.Message);
                cur = cur.InnerException;
                depth++;
            }
            return sb.ToString();
        }
    }

    internal sealed class CtlState
    {
        public object Controller;
        public string Scope = "";
        public int Index = -1;
        public string SubjectId = "";
        public int Status = -1;
        public int FinalStatus = -1;
        public int HpcJobId = -1;
        public int Progress = -1;
        public bool Terminal;
        public bool Ok;
        public bool Fallback;

        // MTDComputationService.ComputationStatus:
        //   0 Configuring 1 NotLaunched 2 Queued 3 Repairing 4 Running
        //   5 Finishing 6 Failed 7 Cancelled 8 Stopped 9 Ok
        private static bool IsTerminalValue(int v)
        {
            return v == 9 || v == 6 || v == 7 || v == 8;
        }

        // True while the computation is Queued / Repairing / Running / Finishing.
        // Used to distinguish "still working" from "was never submitted".
        public bool IsActive()
        {
            return Status == 2 || Status == 3 || Status == 4 || Status == 5;
        }

        public void Refresh()
        {
            Status = Reflect.IntProp(Controller, "Status");
            FinalStatus = Reflect.IntProp(Controller, "FinalStatus");
            HpcJobId = Reflect.IntProp(Controller, "HPCJobId");
            Progress = Reflect.IntProp(Controller, "Progress");
            Terminal = false;
            Ok = false;
            Fallback = false;
            // FinalStatus wins; Status is only consulted when FinalStatus has
            // not been written back yet (statusFallback = true).
            if (IsTerminalValue(FinalStatus))
            {
                Terminal = true;
                Ok = FinalStatus == 9;
            }
            else if (IsTerminalValue(Status))
            {
                Terminal = true;
                Ok = Status == 9;
                Fallback = true;
            }
        }
    }

    internal sealed class SubjectSpec
    {
        public string Token = "";
        public object Subject;
        public string Id = "";
        public string Name = "";
        public string CompId = "";
        public int SynthesisNumber = -1;
        public string Origin = "";
        public string WraAnalysisId = "";
    }

    internal sealed class HostOptions
    {
        public string Kind = "";
        public string ConnectionString = "";
        public string CaseId = "";
        public string Subject = "";
        // Batch: MUP_SEND_SUBJECTS is ';' separated. One process, one controller
        // instance, one Add per subject, one Start of the shared elevation
        // parent. This mirrors MUP's own model: DASController.PrepareCFDBase
        // keeps elevations[caseTopo] inside a controller instance, so every CFD
        // of the case joins the same elevation job and is submitted by it.
        public List<string> Subjects = new List<string>();
        public string Login = "";
        public string MupDir = "";
        public string SettingsFile = "";
        public string VaultUri = "";
        public string FtpUser = "";
        public string FtpPassword = "";
        public string HpcUrl = "";
        public string HpcLogin = "";
        public string HpcPassword = "";
        public string HpcTemplate = "";
        public string HpcVersion = "";
        public string HpcApiMode = "";
        public bool InsecureTls;
        // MUP 计算作业优先级（MeteodynTasks.Schedulers.TaskPriority 枚举名）。
        // 以前宿主把枚举值写死成 0（=VERYLOW），因此自动化发出去的 CFD 永远是最
        // 低优先级；现在由 MUP_SEND_PRIORITY 显式决定，默认 MEDIUM（MUP 常规级）。
        public string Priority = "MEDIUM";
        public int TimeoutMinutes = 240;
        public int PollSeconds = 20;
        public bool NoSubmit;
        public bool DiagGraph;
        public string EventsPath = "";
        public string LogPath = "";

        // kind=fetch only. FetchFiles is a semicolon/comma separated list of
        // Files.Id values, or "@<path>" to read one id per line.
        public string FetchFiles = "";
        public string FetchOutDir = "";
        public bool FetchOverwrite;

        // 枚举名归一化：空值 → MEDIUM；只接受 MUP 的五个 TaskPriority 名字
        // （大小写/空格/连字符不敏感）。非法值返回 null，由 LoadOptions 记问题。
        public static string NormalizePriority(string value)
        {
            if (String.IsNullOrEmpty(value)) return "MEDIUM";
            string text = value.Trim().ToUpperInvariant()
                .Replace(" ", "").Replace("-", "").Replace("_", "");
            if (text == "VERYLOW" || text == "很低" || text == "最低") return "VERYLOW";
            if (text == "LOW" || text == "低") return "LOW";
            if (text == "MEDIUM" || text == "NORMAL" || text == "中" || text == "中等") return "MEDIUM";
            if (text == "HIGH" || text == "高") return "HIGH";
            if (text == "CRITICAL" || text == "紧急" || text == "最高") return "CRITICAL";
            return null;
        }
    }
    internal sealed class HostRunner
    {
        private HostOptions _o;
        private EventWriter _ev;
        private HostLog _log;
        private readonly List<Type> _types = new List<Type>();
        private object _provider;
        private object _caseObj;
        private DateTime _started;

        public int Run(string[] args)
        {
            _started = DateTime.Now;
            try { Console.OutputEncoding = new UTF8Encoding(false); } catch (Exception) { }

            string eventsPath = Env.Get("MUP_SEND_EVENTS");
            string logPath = Env.Get("MUP_SEND_LOG");
            _ev = new EventWriter(eventsPath);
            _log = new HostLog(logPath);
            if (!String.IsNullOrEmpty(eventsPath) && !_ev.FileAvailable)
            {
                // stdout still carries every EVT line; make the loss visible in
                // the human log instead of silently downgrading.
                _log.Line("ERROR cannot open the events file: " + eventsPath);
            }

            List<string> problems = new List<string>();
            _o = new HostOptions();
            try
            {
                LoadOptions(problems);
            }
            catch (Exception ex)
            {
                problems.Add("environment: " + Reflect.Flatten(ex));
            }

            if (problems.Count > 0)
            {
                foreach (string p in problems) _log.Line("CONFIG ERROR: " + p);
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                _ev.Close();
                _log.Close();
                return ExitCodes.ConfigError;
            }

            _log.Line("kind=" + _o.Kind + " case=" + _o.CaseId
                + " subjects=" + _o.Subjects.Count + " [" + String.Join(", ", _o.Subjects.ToArray()) + "]"
                + " login=" + _o.Login + " mupDir=" + _o.MupDir
                + " settings=" + _o.SettingsFile
                + " vault=" + Redact.VaultUri(_o.VaultUri)
                + " ftpUser=" + (String.IsNullOrEmpty(_o.FtpUser) ? "none" : "set")
                + " ftpPassword=" + (String.IsNullOrEmpty(_o.FtpPassword) ? "none" : "set")
                + " hpc=" + _o.HpcUrl + " hpcLogin=" + _o.HpcLogin
                + " template=" + _o.HpcTemplate + " version=" + _o.HpcVersion + " apiMode=" + _o.HpcApiMode
                + " timeoutMin=" + _o.TimeoutMinutes + " pollSec=" + _o.PollSeconds
                + " nosubmit=" + _o.NoSubmit + " diag=" + _o.DiagGraph
                + " insecureTls=" + _o.InsecureTls
                + " fetchFiles=" + (_o.FetchFiles == null ? "" : _o.FetchFiles.Length.ToString(CultureInfo.InvariantCulture) + " chars")
                + " fetchOut=" + _o.FetchOutDir
                + " fetchOverwrite=" + _o.FetchOverwrite);
            _log.Line("db=" + Redact.ConnectionString(_o.ConnectionString));

            int rc = ExitCodes.RuntimeError;
            try
            {
                rc = Execute();
            }
            catch (Exception ex)
            {
                _log.Line("FATAL " + Reflect.Flatten(ex));
                EmitResult(false, ExitCodes.RuntimeError, "error", -1, -1, -1);
                rc = ExitCodes.RuntimeError;
            }

            _ev.Close();
            _log.Close();
            return rc;
        }

        // ------------------------------------------------------------------
        // configuration
        // ------------------------------------------------------------------
        private void LoadOptions(List<string> problems)
        {
            _o.Kind = Env.GetAny(new string[] { "MUP_SEND_KIND" });
            _o.ConnectionString = Env.GetAny(new string[] { "MUP_SEND_DB_CONN", "MUP_SB_CONN" });
            _o.CaseId = Env.GetAny(new string[] { "MUP_SEND_CASE", "MUP_SB_CASE" });
            _o.Subject = Env.GetAny(new string[] { "MUP_SEND_SUBJECT", "MUP_SB_COMP" });
            string subjectsRaw = Env.Get("MUP_SEND_SUBJECTS");
            if (subjectsRaw != null)
            {
                string[] parts = subjectsRaw.Split(
                    new char[] { ';', ',' }, StringSplitOptions.RemoveEmptyEntries);
                for (int i = 0; i < parts.Length; i++)
                {
                    string sid = parts[i].Trim();
                    if (sid.Length == 0) continue;
                    bool seen = false;
                    for (int j = 0; j < _o.Subjects.Count; j++)
                    {
                        if (String.Equals(_o.Subjects[j], sid, StringComparison.OrdinalIgnoreCase))
                        {
                            seen = true;
                            break;
                        }
                    }
                    if (!seen) _o.Subjects.Add(sid);
                }
            }
            if (_o.Subjects.Count == 0 && _o.Subject != null) _o.Subjects.Add(_o.Subject);
            _o.Login = Env.GetAny(new string[] { "MUP_SEND_LOGIN", "MUP_SB_LOGIN" });
            _o.VaultUri = Env.GetAny(new string[] { "MUP_SEND_VAULT_URI", "MUP_SB_VAULT" });
            _o.FtpUser = Env.GetAny(new string[] { "MUP_SEND_FTP_USER", "MUP_FTP_USER" });
            _o.FtpPassword = Env.GetAny(new string[] { "MUP_SEND_FTP_PASSWORD", "MUP_FTP_PW" });
            if (String.IsNullOrEmpty(_o.FtpPassword))
            {
                string pwFile = Env.Get("MUP_FTP_PW_FILE");
                if (pwFile != null) _o.FtpPassword = ReadFirstLineOrNull(pwFile, problems);
            }
            _o.HpcUrl = Env.Get("MUP_SEND_HPC_URL");
            _o.HpcLogin = Env.Get("MUP_SEND_HPC_LOGIN");
            _o.HpcPassword = Env.GetAny(new string[] { "MUP_SEND_HPC_PASSWORD", "MUP_HPC_PW" });
            _o.HpcTemplate = Env.Get("MUP_SEND_HPC_TEMPLATE");
            _o.HpcVersion = Env.Get("MUP_SEND_HPC_VERSION");
            _o.HpcApiMode = Env.Get("MUP_SEND_HPC_API_MODE");
            _o.EventsPath = Env.Get("MUP_SEND_EVENTS");
            _o.LogPath = Env.Get("MUP_SEND_LOG");
            _o.InsecureTls = Env.Flag("MUP_SEND_INSECURE_TLS");
            _o.Priority = HostOptions.NormalizePriority(Env.Get("MUP_SEND_PRIORITY"));
            _o.NoSubmit = Env.Flag("MUP_SEND_NOSUBMIT");
            _o.TimeoutMinutes = Env.Int("MUP_SEND_TIMEOUT_MIN", 240, 1);
            _o.PollSeconds = Env.Int("MUP_SEND_POLL_SEC", 20, 1);
            _o.FetchFiles = Env.Get("MUP_SEND_FETCH_FILES");
            _o.FetchOutDir = Env.Get("MUP_SEND_FETCH_OUT");
            _o.FetchOverwrite = Env.Flag("MUP_SEND_FETCH_OVERWRITE");

            string diag = Env.Get("MUP_SEND_DIAG");
            _o.DiagGraph = diag != null && diag.ToLowerInvariant() == "graph";

            bool isFetch = String.Equals(_o.Kind, "fetch", StringComparison.OrdinalIgnoreCase);
            if (_o.Kind == null) problems.Add("MUP_SEND_KIND is required (cfd|wra|fetch)");
            else if (_o.Kind != "cfd" && _o.Kind != "wra" && !isFetch) problems.Add("MUP_SEND_KIND must be 'cfd', 'wra' or 'fetch'");
            if (_o.ConnectionString == null) problems.Add("MUP_SEND_DB_CONN (or MUP_SB_CONN) is required");
            if (isFetch)
            {
                if (_o.FetchFiles == null) problems.Add("MUP_SEND_FETCH_FILES is required for kind=fetch");
                if (_o.FetchOutDir == null) problems.Add("MUP_SEND_FETCH_OUT is required for kind=fetch");
            }
            else
            {
                if (_o.CaseId == null) problems.Add("MUP_SEND_CASE (or MUP_SB_CASE) is required");
                if (_o.Subjects.Count == 0) problems.Add("MUP_SEND_SUBJECT (or MUP_SB_COMP) is required (MUP_SEND_SUBJECTS for a batch)");
                if (_o.Login == null) problems.Add("MUP_SEND_LOGIN (or MUP_SB_LOGIN) is required");
                if (_o.HpcUrl == null) problems.Add("MUP_SEND_HPC_URL is required");
                if (_o.HpcLogin == null) problems.Add("MUP_SEND_HPC_LOGIN is required");
                if (_o.HpcPassword == null) problems.Add("MUP_SEND_HPC_PASSWORD (or MUP_HPC_PW) is required");
            }
            if (_o.VaultUri == null) problems.Add("MUP_SEND_VAULT_URI (or MUP_SB_VAULT) is required and has no default");
            if (_o.Priority == null) problems.Add("MUP_SEND_PRIORITY must be one of VERYLOW/LOW/MEDIUM/HIGH/CRITICAL");

            if (_o.HpcTemplate == null) _o.HpcTemplate = "MTDJobs";
            if (_o.HpcVersion == null) _o.HpcVersion = "HPC_2019";
            if (_o.HpcApiMode == null) _o.HpcApiMode = "MICROSOFT";

            _o.MupDir = ResolveMupDir();
            if (_o.MupDir == null) problems.Add("MUP_SEND_MUP_DIR could not be resolved (set it explicitly)");

            string settings = Env.GetAny(new string[] { "MUP_SEND_SETTINGS", "MUP_SETTINGS" });
            if (settings == null && _o.MupDir != null) settings = Path.Combine(_o.MupDir, "PROD_MUPSmartClient.ini");
            _o.SettingsFile = settings;
            if (_o.SettingsFile == null) problems.Add("MUP_SEND_SETTINGS (or MUP_SETTINGS) is required");
            else if (!File.Exists(_o.SettingsFile)) problems.Add("settings file not found: " + _o.SettingsFile);

            if (_o.MupDir != null && !Directory.Exists(_o.MupDir)) problems.Add("MUP directory not found: " + _o.MupDir);

            try
            {
                Uri v = new Uri(_o.VaultUri);
                if (!v.IsFile)
                {
                    if (!String.IsNullOrEmpty(v.UserInfo) && v.UserInfo.IndexOf(':') >= 0)
                    {
                        problems.Add("vault URI 内嵌口令不被接受: " + Redact.VaultUri(_o.VaultUri));
                    }
                    else if (String.IsNullOrEmpty(v.UserInfo)
                             && String.IsNullOrEmpty(_o.FtpUser)
                             && !String.IsNullOrEmpty(_o.FtpPassword))
                    {
                        problems.Add("FTP password was provided but no user name "
                                     + "(vault URI userinfo and MUP_SEND_FTP_USER are both empty)");
                    }
                    else if (!String.IsNullOrEmpty(v.UserInfo))
                    {
                        _log.Line("vault URI carries user info; it will never be printed or stored verbatim");
                    }
                    else if (!String.IsNullOrEmpty(_o.FtpUser))
                    {
                        _log.Line("vault user name from MUP_SEND_FTP_USER (URI carries none)");
                    }
                }
                else if (!String.IsNullOrEmpty(v.UserInfo))
                {
                    _log.Line("vault URI carries user info; it will never be printed or stored verbatim");
                }
            }
            catch (Exception ex)
            {
                problems.Add("MUP_SEND_VAULT_URI is not a valid URI: " + ex.Message);
            }
        }

        private string ReadFirstLineOrNull(string path, List<string> problems)
        {
            if (String.IsNullOrEmpty(path))
            {
                if (problems != null) problems.Add("MUP_FTP_PW_FILE path is empty");
                return null;
            }
            if (!File.Exists(path))
            {
                if (problems != null) problems.Add("MUP_FTP_PW_FILE not found: " + path);
                return null;
            }
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                using (StreamReader reader = new StreamReader(fs, Encoding.UTF8, true))
                {
                    string line = reader.ReadLine();
                    if (line == null || line.Length == 0)
                    {
                        if (problems != null) problems.Add("MUP_FTP_PW_FILE is empty: " + path);
                        return null;
                    }
                    return line.TrimEnd(new char[] { '\r', '\n' });
                }
            }
            catch (Exception ex)
            {
                if (problems != null) problems.Add("cannot read MUP_FTP_PW_FILE: " + path + " (" + ex.GetType().Name + ")");
                return null;
            }
        }

        private string ResolveMupDir()
        {
            string explicitDir = Env.Get("MUP_SEND_MUP_DIR");
            if (explicitDir != null) return explicitDir;

            string hDrive = "H:\\Program Files\\Meteodyn\\MeteodynUniverse";
            string cDrive = "C:\\Program Files\\Meteodyn\\MeteodynUniverse";
            if (Directory.Exists(hDrive)) return hDrive;
            if (Directory.Exists(cDrive)) return cDrive;

            string install = Env.Get("MUP_INSTALL_DIR");
            if (install != null) return install;
            return hDrive;
        }

        // ------------------------------------------------------------------
        // events
        // ------------------------------------------------------------------
        private void EmitStage(string stage, bool ok, string note)
        {
            string json = "{\"event\":\"stage\",\"stage\":" + Json.Str(stage)
                + ",\"ok\":" + Json.Bool(ok);
            if (note != null) json += ",\"note\":" + Json.Str(note);
            json += "}";
            _ev.Emit(json);
            _log.Line("stage " + stage + " ok=" + ok + (note == null ? "" : " (" + note + ")"));
        }

        private void EmitSubject(int index, string subjectId, string kind, string id, string name, string compId, int synthesisNumber, string origin, string extra)
        {
            string json = "{\"event\":\"subject\",\"index\":" + Json.Num(index)
                + ",\"subjectId\":" + Json.Str(subjectId)
                + ",\"kind\":" + Json.Str(kind)
                + ",\"id\":" + Json.Str(id)
                + ",\"name\":" + Json.Str(name)
                + ",\"compId\":" + Json.Str(compId)
                + ",\"synthesisNumber\":" + Json.Num(synthesisNumber)
                + ",\"origin\":" + Json.Str(origin);
            if (extra != null) json += "," + extra;
            json += "}";
            _ev.Emit(json);
            _log.Line("subject[" + index + "] kind=" + kind + " id=" + id + " name=" + name + " compId=" + compId
                + " synthesisNumber=" + synthesisNumber + " origin=" + origin);
        }

        private void EmitAdd(string returned, List<string> errors)
        {
            EmitAdd(-1, "", returned, errors);
        }

        private void EmitAdd(int index, string subjectId, string returned, List<string> errors)
        {
            int count = errors == null ? 0 : errors.Count;
            string json = "{\"event\":\"add\",\"index\":" + Json.Num(index)
                + ",\"subjectId\":" + Json.Str(subjectId)
                + ",\"returned\":" + Json.Str(returned)
                + ",\"errorCount\":" + Json.Num(count);
            if (count > 0)
            {
                json += ",\"errors\":[";
                for (int i = 0; i < errors.Count; i++)
                {
                    if (i > 0) json += ",";
                    json += Json.Str(errors[i]);
                }
                json += "]";
            }
            json += "}";
            _ev.Emit(json);
            _log.Line("add returned=" + returned + " errorCount=" + count);
        }

        private void EmitStart(string target, bool ok, int hpcJobId, string note)
        {
            EmitStart(-1, "", target, ok, hpcJobId, note);
        }

        private void EmitStart(int index, string subjectId, string target, bool ok, int hpcJobId, string note)
        {
            string json = "{\"event\":\"start\",\"index\":" + Json.Num(index)
                + ",\"subjectId\":" + Json.Str(subjectId)
                + ",\"target\":" + Json.Str(target)
                + ",\"ok\":" + Json.Bool(ok)
                + ",\"hpcJobId\":" + Json.Num(hpcJobId);
            if (note != null) json += ",\"note\":" + Json.Str(note);
            json += "}";
            _ev.Emit(json);
            _log.Line("start[" + index + "] target=" + target + " ok=" + ok + " hpcJobId=" + hpcJobId + (note == null ? "" : " (" + note + ")"));
        }

        private void EmitPoll(int elapsedSec, CtlState state)
        {
            string json = "{\"event\":\"poll\",\"elapsedSec\":" + Json.Num(elapsedSec)
                + ",\"index\":" + Json.Num(state.Index)
                + ",\"subjectId\":" + Json.Str(state.SubjectId)
                + ",\"scope\":" + Json.Str(state.Scope)
                + ",\"status\":" + Json.Num(state.Status)
                + ",\"finalStatus\":" + Json.Num(state.FinalStatus)
                + ",\"hpcJobId\":" + Json.Num(state.HpcJobId)
                + ",\"progress\":" + Json.Num(state.Progress)
                + ",\"terminal\":" + Json.Bool(state.Terminal)
                + ",\"statusFallback\":" + Json.Bool(state.Fallback);
            json += "}";
            _ev.Emit(json);
        }

        private void EmitResult(bool ok, int exitCode, string reason, int status, int finalStatus, int hpcJobId)
        {
            int elapsed = (int)(DateTime.Now - _started).TotalSeconds;
            string json = "{\"event\":\"result\",\"ok\":" + Json.Bool(ok)
                + ",\"exitCode\":" + Json.Num(exitCode)
                + ",\"reason\":" + Json.Str(reason)
                + ",\"status\":" + Json.Num(status)
                + ",\"finalStatus\":" + Json.Num(finalStatus)
                + ",\"hpcJobId\":" + Json.Num(hpcJobId)
                + ",\"elapsedSec\":" + Json.Num(elapsed);
            json += "}";
            _ev.Emit(json);
            _log.Line("result ok=" + ok + " exitCode=" + exitCode + " reason=" + reason
                + " status=" + status + " finalStatus=" + finalStatus + " hpcJobId=" + hpcJobId
                + " elapsedSec=" + elapsed);
        }

        // Batch result: keeps every legacy field of EmitResult (status /
        // finalStatus / hpcJobId of the first subject) and adds the full
        // per-subject table so the caller can attribute each job. A single
        // subject run produces the same table with one entry, which keeps the
        // Python receipt parser on one shape.
        private void EmitResultWithSubjects(bool ok, int exitCode, string reason, List<CtlState> targets, CtlState elevation)
        {
            CtlState first = targets.Count > 0 ? targets[0] : null;
            int status = first == null ? -1 : first.Status;
            int finalStatus = first == null ? -1 : first.FinalStatus;
            int hpcJobId = first == null ? -1 : first.HpcJobId;
            int elapsed = (int)(DateTime.Now - _started).TotalSeconds;
            string json = "{\"event\":\"result\",\"ok\":" + Json.Bool(ok)
                + ",\"exitCode\":" + Json.Num(exitCode)
                + ",\"reason\":" + Json.Str(reason)
                + ",\"status\":" + Json.Num(status)
                + ",\"finalStatus\":" + Json.Num(finalStatus)
                + ",\"hpcJobId\":" + Json.Num(hpcJobId)
                + ",\"elapsedSec\":" + Json.Num(elapsed)
                + ",\"count\":" + Json.Num(targets.Count)
                + ",\"subjects\":[";
            for (int i = 0; i < targets.Count; i++)
            {
                CtlState t = targets[i];
                if (i > 0) json += ",";
                json += "{\"index\":" + Json.Num(t.Index)
                    + ",\"subjectId\":" + Json.Str(t.SubjectId)
                    + ",\"scope\":" + Json.Str(t.Scope)
                    + ",\"status\":" + Json.Num(t.Status)
                    + ",\"finalStatus\":" + Json.Num(t.FinalStatus)
                    + ",\"hpcJobId\":" + Json.Num(t.HpcJobId)
                    + ",\"progress\":" + Json.Num(t.Progress)
                    + ",\"terminal\":" + Json.Bool(t.Terminal)
                    + ",\"ok\":" + Json.Bool(t.Ok) + "}";
            }
            json += "]";
            if (elevation != null)
            {
                json += ",\"elevation\":{\"status\":" + Json.Num(elevation.Status)
                    + ",\"finalStatus\":" + Json.Num(elevation.FinalStatus)
                    + ",\"hpcJobId\":" + Json.Num(elevation.HpcJobId)
                    + ",\"terminal\":" + Json.Bool(elevation.Terminal)
                    + ",\"ok\":" + Json.Bool(elevation.Ok) + "}";
            }
            json += "}";
            _ev.Emit(json);
            _log.Line("result ok=" + ok + " exitCode=" + exitCode + " reason=" + reason
                + " subjects=" + targets.Count + " elapsedSec=" + elapsed);
            for (int i = 0; i < targets.Count; i++)
            {
                CtlState t = targets[i];
                _log.Line("  subject[" + t.Index + "] status=" + t.Status + " finalStatus=" + t.FinalStatus
                    + " hpcJobId=" + t.HpcJobId + " ok=" + t.Ok);
            }
        }

        private void EmitGraph(string kind, string id, string extra)
        {
            string json = "{\"event\":\"graph\",\"kind\":" + Json.Str(kind)
                + ",\"id\":" + Json.Str(id);
            if (extra != null) json += "," + extra;
            json += "}";
            _ev.Emit(json);
        }

        private void EmitFetch(string id, string name, string path, long localSize,
            long expectedSize, int remoteStatus, bool sizeOk, string error)
        {
            string json = "{\"event\":\"fetch\",\"id\":" + Json.Str(id);
            if (name != null) json += ",\"name\":" + Json.Str(name);
            if (path != null) json += ",\"path\":" + Json.Str(path);
            json += ",\"size\":" + Json.Num(localSize)
                + ",\"expectedSize\":" + Json.Num(expectedSize)
                + ",\"remoteStatus\":" + Json.Num(remoteStatus)
                + ",\"sizeOk\":" + Json.Bool(sizeOk);
            if (error != null) json += ",\"error\":" + Json.Str(error);
            json += "}";
            _ev.Emit(json);
            _log.Line("fetch " + (error == null ? "ok" : "FAILED")
                + " id=" + id
                + " name=" + (name == null ? "" : name)
                + " size=" + localSize + "/" + expectedSize
                + " remoteStatus=" + remoteStatus
                + (error == null ? "" : " error=" + error));
        }

        private void EmitFetchSummary(int requested, int ok, int failed, string outDir)
        {
            string json = "{\"event\":\"fetch_summary\",\"requested\":" + Json.Num(requested)
                + ",\"ok\":" + Json.Num(ok)
                + ",\"failed\":" + Json.Num(failed)
                + ",\"outDir\":" + Json.Str(outDir)
                + "}";
            _ev.Emit(json);
            _log.Line("fetch_summary requested=" + requested + " ok=" + ok
                + " failed=" + failed + " outDir=" + outDir);
        }
        // ------------------------------------------------------------------
        // main flow
        // ------------------------------------------------------------------
        private int Execute()
        {
            bool isCfd = _o.Kind == "cfd";

            // The intranet cluster (HPC 2019 / Microsoft API mode) needs TLS 1.2.
            // The .NET 4.0 default may only offer TLS 1.0, which makes the job POST
            // fail with "could not create SSL/TLS secure channel". The numeric
            // values keep this compilable against the legacy reference assemblies.
            try
            {
                ServicePointManager.SecurityProtocol =
                    SecurityProtocolType.Tls
                    | (SecurityProtocolType)768   // Tls11
                    | (SecurityProtocolType)3072; // Tls12
                _log.Line("TLS protocols enabled: TLS 1.0 / 1.1 / 1.2");
            }
            catch (Exception ex)
            {
                _log.Line("cannot extend the TLS protocol set: " + ex.Message);
            }

            if (_o.InsecureTls)
            {
                _log.Line("WARNING MUP_SEND_INSECURE_TLS=1: self signed certificates are accepted. Never use this against a production cluster.");
                ServicePointManager.ServerCertificateValidationCallback = delegate { return true; };
            }

            LoadAssemblies();

            // ---- principal -------------------------------------------------
            object principal = CreatePrincipal();
            if (principal == null) return ExitCodes.RuntimeError;
            EmitStage("principal", true, "thread principal installed");

            // ---- application suite ----------------------------------------
            object suite = BuildSuite();
            if (suite == null) return ExitCodes.RuntimeError;
            EmitStage("suite", true, Path.GetFileName(_o.SettingsFile));

            // ---- database provider ----------------------------------------
            object provider = BuildProvider();
            if (provider == null) return ExitCodes.RuntimeError;
            EmitStage("provider", true, provider.GetType().FullName);

            // ---- vault ------------------------------------------------------
            object vault = BuildVault();
            if (vault == null)
            {
                EmitStage("vault", false, "vault initialization failed");
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }
            EmitStage("vault", true, Redact.VaultUri(_o.VaultUri));

            // ---- fetch mode -------------------------------------------------
            // No compute object, no controller, no HPC login: the fetch path is
            // deliberately separate so a result pull can never submit a job.
            if (String.Equals(_o.Kind, "fetch", StringComparison.OrdinalIgnoreCase))
            {
                return RunFetch(provider, vault);
            }

            // ---- container + managers ---------------------------------------
            object container = BuildContainer(provider, vault);
            if (container == null) return ExitCodes.RuntimeError;
            EmitStage("container", true, "MTDManagerContainer with a strongly typed manager array");

            // ---- HPC settings ------------------------------------------------
            object[] hpc = BuildHpc();
            if (hpc == null) return ExitCodes.RuntimeError;
            EmitStage("hpc", true, "url=" + _o.HpcUrl + " template=" + _o.HpcTemplate + " version=" + _o.HpcVersion + " apiMode=" + _o.HpcApiMode);

            // ---- login identity ------------------------------------------------
            if (!RegisterLogin(provider)) return ExitCodes.RuntimeError;
            EmitStage("login", true, _o.Login);

            // ---- case ------------------------------------------------------------
            _caseObj = FetchCase(provider);
            if (_caseObj == null)
            {
                _log.Line("case not found: " + _o.CaseId);
                EmitStage("subject", false, "case not found: " + _o.CaseId);
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }

            // ---- subjects ----------------------------------------------------------
            // Batch semantics: resolve and pre-flight EVERY subject before any
            // Add. One failure aborts the whole run (fail closed): a partially
            // submitted batch would leave cluster jobs running that the caller
            // never asked for and could no longer attribute.
            List<SubjectSpec> specs = new List<SubjectSpec>();
            if (isCfd && !PrepareCaseCfdContainers(provider))
            {
                EmitStage("subject", false, "case CFD DataContainer preparation failed (see host log)");
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }
            for (int i = 0; i < _o.Subjects.Count; i++)
            {
                string token = _o.Subjects[i];
                SubjectSpec spec = new SubjectSpec();
                spec.Token = token;
                if (isCfd)
                {
                    spec.Subject = ResolveCfdSubject(provider, token,
                        out spec.Id, out spec.Name, out spec.CompId, out spec.Origin);
                    if (spec.Subject == null)
                    {
                        EmitStage("subject", false,
                            "CFD object not found or its read-only preconditions failed for subject " + token);
                        EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                        return ExitCodes.ConfigError;
                    }
                    EmitSubject(i, spec.Id, "cfd", spec.Id, spec.Name, spec.CompId, -1, spec.Origin, null);
                }
                else
                {
                    string wraAnalysisId = "";
                    spec.Subject = ResolveWraSubject(provider, token,
                        out spec.Id, out spec.Name, out spec.CompId,
                        out spec.SynthesisNumber, out spec.Origin, out wraAnalysisId);
                    if (spec.Subject == null)
                    {
                        EmitStage("subject", false,
                            "WRA object not found or its read-only preconditions failed for subject "
                            + token + " (case " + _o.CaseId + ")");
                        EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                        return ExitCodes.ConfigError;
                    }
                    spec.WraAnalysisId = wraAnalysisId;
                    string extra = "\"wraAnalysisId\":" + Json.Str(wraAnalysisId)
                        + ",\"allCfds\":" + Json.Num(Reflect.CountOf(Reflect.GetProp(spec.Subject, "AllCfds")))
                        + ",\"parametersOk\":" + Json.Bool(Reflect.GetProp(spec.Subject, "Parameters") != null)
                        + ",\"resultsFiles\":" + Json.Num(Reflect.CountOf(Reflect.GetProp(spec.Subject, "ResultsFiles")))
                        + ",\"outputsOk\":" + Json.Bool(Reflect.GetProp(spec.Subject, "Outputs") != null)
                        + ",\"dataContainerOk\":" + Json.Bool(Reflect.GetProp(spec.Subject, "DataContainer") != null)
                        + ",\"isLoaded\":" + Json.Bool(IsTrue(Reflect.GetProp(spec.Subject, "IsLoaded")));
                    EmitSubject(i, spec.Id, "wra", spec.Id, spec.Name, spec.CompId,
                        spec.SynthesisNumber, spec.Origin, extra);
                }

                // ---- WRA pre-flight (read only, fail closed) -----------------
                if (!isCfd)
                {
                    int check = CheckWraCfdReady(spec.WraAnalysisId);
                    if (check != 0)
                    {
                        bool strict = !_o.NoSubmit && !_o.DiagGraph;
                        if (strict)
                        {
                            EmitStage("subject", false,
                                "WRA CFD pre-flight check failed for WRAAnalysis.Id=" + spec.WraAnalysisId);
                            EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                            return ExitCodes.ConfigError;
                        }
                        _log.Line("WARNING WRA CFD pre-flight check failed for WRAAnalysis.Id="
                            + spec.WraAnalysisId + " (dry run mode: not blocking)");
                    }
                    else
                    {
                        EmitStage("subject", true,
                            "WRA CFD pre-flight check passed for WRAAnalysis.Id=" + spec.WraAnalysisId);
                    }
                }
                specs.Add(spec);
            }
            EmitStage("subject", true, specs.Count + " subject(s) resolved and pre-flighted");

            // ---- controller + dispatcher ------------------------------------------
            object dispatcher = BuildDispatcher();
            if (dispatcher == null) return ExitCodes.RuntimeError;

            Type controllerType = Reflect.FindType(_types, isCfd ? "MUPDASController" : "WRAAnalysisController");
            if (controllerType == null)
            {
                _log.Line("controller type not found: " + (isCfd ? "MUPDASController" : "WRAAnalysisController"));
                EmitStage("register", false, "controller type missing");
                EmitResult(false, ExitCodes.RuntimeError, "error", -1, -1, -1);
                return ExitCodes.RuntimeError;
            }

            object controller = Reflect.New(controllerType, new object[] { container, hpc[0], hpc[1] });
            if (controller is Exception)
            {
                _log.Line("controller construction failed: " + Reflect.Flatten((Exception)controller));
                EmitStage("register", false, "controller construction failed");
                EmitResult(false, ExitCodes.RuntimeError, "error", -1, -1, -1);
                return ExitCodes.RuntimeError;
            }

            if (!RegisterController(dispatcher, controller, isCfd))
            {
                EmitStage("register", false, "RegisterController returned false");
                EmitResult(false, ExitCodes.RuntimeError, "error", -1, -1, -1);
                return ExitCodes.RuntimeError;
            }
            EmitStage("register", true, controllerType.FullName);

            // ---- diagnostic graph ---------------------------------------------------
            if (_o.DiagGraph)
            {
                for (int i = 0; i < specs.Count; i++)
                {
                    EmitGraph(isCfd ? "cfd" : "wra", specs[i].Id, GraphExtra(specs[i].Subject, isCfd));
                }
                _log.Line("diag mode: object graph dumped, no Add performed");
                EmitResult(true, ExitCodes.Diag, "diag", -1, -1, -1);
                return ExitCodes.Diag;
            }

            // ---- dry run --------------------------------------------------------------
            if (_o.NoSubmit)
            {
                _log.Line("nosubmit mode: assembly chain verified, Add is NOT called");
                EmitResult(true, ExitCodes.NoSubmit, "nosubmit", -1, -1, -1);
                return ExitCodes.NoSubmit;
            }

            // ---- Add: exactly one call per subject --------------------------------
            MethodInfo addMethod = null;
            try
            {
                Type dispatcherType = dispatcher.GetType();
                MethodInfo[] adds = dispatcherType.GetMethods(BindingFlags.Public | BindingFlags.Instance);
                for (int i = 0; i < adds.Length; i++)
                {
                    if (adds[i].Name == "Add" && adds[i].GetParameters().Length == 4)
                    {
                        addMethod = adds[i];
                        break;
                    }
                }
                if (addMethod == null) throw new InvalidOperationException("dispatcher.Add(object, bool, bool, out errors) not found");
            }
            catch (Exception ex)
            {
                _log.Line("dispatcher.Add lookup failed: " + Reflect.Flatten(ex));
                EmitAdd("EXCEPTION", null);
                EmitResult(false, ExitCodes.AddThrew, "error", -1, -1, -1);
                return ExitCodes.AddThrew;
            }

            List<CtlState> targets = new List<CtlState>();
            for (int i = 0; i < specs.Count; i++)
            {
                SubjectSpec spec = specs[i];
                object controllerResult = null;
                List<string> addErrors = null;
                try
                {
                    object[] addArgs = new object[] { spec.Subject, true, false, null };
                    _log.Line("calling dispatcher.Add(subject[" + i + "] " + spec.Id
                        + ", hpc=true, ignoreMemory=false, out errors) - one Add per subject");
                    controllerResult = addMethod.Invoke(dispatcher, addArgs);
                    addErrors = addArgs[3] as List<string>;
                }
                catch (TargetInvocationException tie)
                {
                    Exception inner = tie.InnerException ?? tie;
                    _log.Line("dispatcher.Add threw for subject[" + i + "] " + spec.Id + ": " + Reflect.Flatten(inner));
                    EmitAdd(i, spec.Id, "EXCEPTION", addErrors);
                    EmitResult(false, ExitCodes.AddThrew, "error", -1, -1, -1);
                    return ExitCodes.AddThrew;
                }
                catch (Exception ex)
                {
                    _log.Line("dispatcher.Add failed for subject[" + i + "] " + spec.Id + ": " + Reflect.Flatten(ex));
                    EmitAdd(i, spec.Id, "EXCEPTION", addErrors);
                    EmitResult(false, ExitCodes.AddThrew, "error", -1, -1, -1);
                    return ExitCodes.AddThrew;
                }

                if (controllerResult == null)
                {
                    EmitAdd(i, spec.Id, "NULL", addErrors);
                    _log.Line("dispatcher.Add returned null for subject[" + i + "] " + spec.Id
                        + ": no controller matched the object");
                    EmitResult(false, ExitCodes.AddReturnedNull, "error", -1, -1, -1);
                    return ExitCodes.AddReturnedNull;
                }
                EmitAdd(i, spec.Id, "MTDComputationControllerObject", addErrors);

                CtlState t = new CtlState();
                t.Controller = controllerResult;
                t.Scope = isCfd ? "cfd" : "wra";
                t.Index = i;
                t.SubjectId = spec.Id;
                targets.Add(t);
            }

            // ---- start ------------------------------------------------------------------
            // MUP's own model: one elevation job per case. DASController keeps
            // elevations[caseTopo] per controller instance, every CFD of the case
            // joins it (MTDComputationControllerObject.Join) and is submitted by
            // the elevation's StartChilds when it finishes. Starting the shared
            // elevation once therefore covers all of its children. A CFD that
            // PrepareCFDBase decided to run standalone (elevation already
            // delivered, job id passed as -1) has no parent and is started
            // directly.
            CtlState elevation = null;
            if (isCfd)
            {
                object elevationController = null;
                object[] parents = new object[targets.Count];
                int withParent = 0;
                int ambiguous = 0;
                bool multipleElevations = false;
                for (int i = 0; i < targets.Count; i++)
                {
                    int parentCount = 0;
                    object parent = FindElevationParent(targets[i].Controller, out parentCount);
                    parents[i] = parent;
                    if (parent != null)
                    {
                        withParent++;
                        if (elevationController == null) elevationController = parent;
                        else if (!Object.ReferenceEquals(elevationController, parent)) multipleElevations = true;
                    }
                    else if (parentCount > 0)
                    {
                        ambiguous++;
                    }
                }

                if (ambiguous > 0 || multipleElevations || (withParent > 0 && elevationController == null))
                {
                    EmitStart("elevation", false, -1,
                        "ambiguous or multiple elevation parents across the batch; failing closed");
                    _log.Line("ERROR batch parents are not one shared elevation: withParent=" + withParent
                        + " ambiguous=" + ambiguous + " multipleElevations=" + Json.Bool(multipleElevations)
                        + (elevationController == null ? " (none identifiable)" : ""));
                    EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                    return ExitCodes.ConfigError;
                }

                if (elevationController != null)
                {
                    elevation = new CtlState();
                    elevation.Controller = elevationController;
                    elevation.Scope = "elevation";
                    bool started = StartController(elevationController);
                    EmitStart("elevation", started, Reflect.IntProp(elevationController, "HPCJobId"),
                        "one shared elevation started once; all " + withParent
                        + " CFD child(ren) are submitted by the framework");
                }

                for (int i = 0; i < targets.Count; i++)
                {
                    CtlState t = targets[i];
                    if (parents[i] != null) continue;   // submitted by the shared elevation
                    // Standalone: Start(false) returning false may mean "already
                    // running" (Status=4), so only fail fast on NotLaunched(1).
                    bool started = StartController(t.Controller);
                    EmitStart(t.Index, t.SubjectId, "cfd", started, Reflect.IntProp(t.Controller, "HPCJobId"),
                        elevation == null
                            ? "standalone CFD: no elevation parent; the CFD controller was started directly"
                            : "CFD had no elevation parent (elevation already delivered); started directly");
                    if (!started && Reflect.IntProp(t.Controller, "Status") == 1)
                    {
                        _log.Line("ERROR standalone Start returned false for subject[" + t.Index
                            + "] while Status is still NotLaunched(1)");
                        EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                        return ExitCodes.ConfigError;
                    }
                }
            }
            else
            {
                // A WRA synthesis has no elevation parent chain: start each one.
                for (int i = 0; i < targets.Count; i++)
                {
                    CtlState t = targets[i];
                    bool started = StartController(t.Controller);
                    EmitStart(t.Index, t.SubjectId, "wra", started, Reflect.IntProp(t.Controller, "HPCJobId"), null);
                }
            }

            // ---- keep alive ----------------------------------------------------------------
            return KeepAlive(targets, elevation);
        }
        // ------------------------------------------------------------------
        // assembly pieces
        // ------------------------------------------------------------------
        // Note: an anonymous delegate is used on purpose. The delegate type of
        // ServicePointManager.ServerCertificateValidationCallback does not live in
        // the reference set that the legacy .NET 4.0 compiler exposes, so the
        // parameter types cannot be named here.

        private void LoadAssemblies()
        {
            try { AppDomain.CurrentDomain.SetData("APPBASE", _o.MupDir); } catch (Exception) { }

            string[] files;
            try { files = Directory.GetFiles(_o.MupDir, "*.dll"); }
            catch (Exception ex)
            {
                _log.Line("cannot enumerate the MUP directory: " + Reflect.Flatten(ex));
                return;
            }

            List<string> prefixes = new List<string>();
            prefixes.Add("MTD");
            prefixes.Add("MUP");
            prefixes.Add("DAS");
            prefixes.Add("MBA");
            prefixes.Add("MeteodynTasks");

            int loaded = 0;
            int failed = 0;
            for (int i = 0; i < files.Length; i++)
            {
                string fn = Path.GetFileName(files[i]);
                bool wanted = false;
                for (int p = 0; p < prefixes.Count; p++)
                {
                    if (fn.StartsWith(prefixes[p], StringComparison.OrdinalIgnoreCase)) { wanted = true; break; }
                }
                if (!wanted) continue;
                try { Assembly.LoadFrom(files[i]); loaded++; }
                catch (Exception) { failed++; }
            }

            // WRAAnalysisController.dll does not match any of the prefixes above
            // but it carries WRAAnalysis.Controller.WRAAnalysisController.
            string wraController = Path.Combine(_o.MupDir, "WRAAnalysisController.dll");
            if (File.Exists(wraController))
            {
                try { Assembly.LoadFrom(wraController); loaded++; }
                catch (Exception ex)
                {
                    failed++;
                    _log.Line("failed to load WRAAnalysisController.dll: " + Reflect.Flatten(ex));
                }
            }
            else
            {
                _log.Line("WRAAnalysisController.dll not found in " + _o.MupDir);
            }

            Assembly[] assemblies = AppDomain.CurrentDomain.GetAssemblies();
            for (int a = 0; a < assemblies.Length; a++)
            {
                Type[] types = null;
                try { types = assemblies[a].GetTypes(); }
                catch (ReflectionTypeLoadException ex) { types = ex.Types; }
                catch (Exception) { continue; }
                if (types == null) continue;
                for (int t = 0; t < types.Length; t++)
                {
                    if (types[t] != null) _types.Add(types[t]);
                }
            }
            _log.Line("assemblies loaded=" + loaded + " failed=" + failed + " types=" + _types.Count);
        }

        private object CreatePrincipal()
        {
            Type principalType = Reflect.FindType(_types, "MTDAuthPrincipal");
            if (principalType == null)
            {
                _log.Line("MTDAuthPrincipal not found");
                return null;
            }
            object principal = Reflect.New(principalType, new object[0]);
            if (principal is Exception)
            {
                _log.Line("principal construction failed: " + Reflect.Flatten((Exception)principal));
                return null;
            }
            try { Thread.CurrentPrincipal = principal as IPrincipal; }
            catch (Exception ex) { _log.Line("cannot set Thread.CurrentPrincipal: " + ex.Message); }
            return principal;
        }

        private object BuildSuite()
        {
            Type managerType = Reflect.FindType(_types, "ApplicationSuiteManager");
            Type adapterType = Reflect.FindType(_types, "ApplicationSuiteAdapter");
            if (managerType == null || adapterType == null)
            {
                _log.Line("ApplicationSuiteManager / ApplicationSuiteAdapter not found");
                return null;
            }
            object suite = Reflect.New(adapterType, new object[] { _o.SettingsFile });
            if (suite is Exception)
            {
                _log.Line("ApplicationSuiteAdapter failed for " + _o.SettingsFile + ": " + Reflect.Flatten((Exception)suite));
                return null;
            }
            try
            {
                managerType.GetMethod("SetApplicationSuite").Invoke(null, new object[] { suite });
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("SetApplicationSuite failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return null;
            }
            catch (Exception ex)
            {
                _log.Line("SetApplicationSuite failed: " + Reflect.Flatten(ex));
                return null;
            }
            return suite;
        }

        private object BuildProvider()
        {
            Type factoryType = Reflect.FindType(_types, "MUPDbProviderFactory");
            Type connectionType = Reflect.FindType(_types, "MTDDbConnection");
            if (factoryType == null || connectionType == null)
            {
                _log.Line("MUPDbProviderFactory / MTDDbConnection not found");
                return null;
            }
            object factory = Reflect.New(factoryType, new object[0]);
            if (factory is Exception)
            {
                _log.Line("provider factory construction failed: " + Reflect.Flatten((Exception)factory));
                return null;
            }
            object connection = Reflect.New(connectionType, new object[] { _o.ConnectionString, "System.Data.SqlClient" });
            if (connection is Exception)
            {
                _log.Line("MTDDbConnection failed: " + Reflect.Flatten((Exception)connection));
                return null;
            }
            try
            {
                MethodInfo create = factoryType.GetMethod("CreateProvider");
                object provider = create.Invoke(factory, new object[] { connection });
                if (provider == null)
                {
                    _log.Line("CreateProvider returned null");
                    return null;
                }
                _provider = provider;
                return provider;
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("CreateProvider failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return null;
            }
            catch (Exception ex)
            {
                _log.Line("CreateProvider failed: " + Reflect.Flatten(ex));
                return null;
            }
        }

        private object BuildVault()
        {
            Uri uri;
            if (!Uri.TryCreate(_o.VaultUri, UriKind.Absolute, out uri))
            {
                _log.Line("vault URI is not an absolute URI");
                return null;
            }
            // A local MUP configuration (FTP IsLocal=true) stores the vault as a
            // directory (local_<user>_<guid>). The shipped local vault type takes
            // that root as a string, while the remote type takes a Uri. Supporting
            // both lets the same fetch path run against a local vault (offline
            // verification) and against the intranet FTP vault.
            if (uri.IsFile)
            {
                Type localType = Reflect.FindType(_types, "MTDLocalFileVault");
                if (localType == null)
                {
                    _log.Line("MTDLocalFileVault not found");
                    return null;
                }
                // MTDLocalFileVault is a singleton with a private ctor; point the
                // singleton at the caller's vault root through RootPath.
                object local = null;
                try
                {
                    PropertyInfo instanceProp = localType.GetProperty(
                        "Instance", BindingFlags.Public | BindingFlags.Static);
                    if (instanceProp != null) local = instanceProp.GetValue(null, null);
                    PropertyInfo rootProp = localType.GetProperty(
                        "RootPath", BindingFlags.Public | BindingFlags.Instance);
                    if (local != null && rootProp != null
                        && rootProp.GetSetMethod() != null)
                    {
                        rootProp.SetValue(local, uri.LocalPath, null);
                    }
                }
                catch (Exception ex)
                {
                    _log.Line("MTDLocalFileVault failed: " + Reflect.Flatten(ex));
                    return null;
                }
                if (local == null)
                {
                    _log.Line("MTDLocalFileVault.Instance not found");
                    return null;
                }
                _log.Line("vault kind=local root=" + uri.LocalPath);
                return local;
            }
            // Remote vault branch (ftps/ftp/http/https)
            string userInfo = uri.UserInfo;
            string user = "";
            if (!String.IsNullOrEmpty(userInfo))
            {
                if (userInfo.IndexOf(':') >= 0)
                {
                    _log.Line("CONFIG ERROR: vault URI 内嵌口令不被接受: " + Redact.VaultUri(_o.VaultUri));
                    return null;
                }
                user = Uri.UnescapeDataString(userInfo);
                if (user.IndexOf(':') >= 0)
                {
                    _log.Line("CONFIG ERROR: vault URI 内嵌口令不被接受: " + Redact.VaultUri(_o.VaultUri));
                    return null;
                }
            }
            if (String.IsNullOrEmpty(user))
            {
                // MUP 原生配置的 vault URI 只有 protocol://host[:port]，用户名与口令
                // 分开提供（IL: MTDRemoteFileVaultConfiguration::BuildVault 先拼
                // {PROTOCOL}://{HOST}[:PORT]，再单独 new NetworkCredential(USER,
                // PASSWORD)）。所以 URI 没带用户名不是错误——接受调用方显式给的
                // MUP_SEND_FTP_USER，别把 MUP 形状的配置判死。
                user = (_o.FtpUser ?? "").Trim();
                if (user.IndexOf(':') >= 0)
                {
                    _log.Line("CONFIG ERROR: FTP user name must not contain ':'");
                    return null;
                }
            }

            bool hasPassword = !String.IsNullOrEmpty(_o.FtpPassword);
            if (String.IsNullOrEmpty(user) && hasPassword)
            {
                _log.Line("CONFIG ERROR: FTP password was provided but no user name "
                          + "(vault URI userinfo and MUP_SEND_FTP_USER are both empty)");
                return null;
            }

            Type vaultType = Reflect.FindType(_types, "MTDRemoteFileVault");
            if (vaultType == null)
            {
                _log.Line("MTDRemoteFileVault not found");
                return null;
            }
            object vault = Reflect.New(vaultType, new object[] { uri });
            if (vault is Exception)
            {
                _log.Line("MTDRemoteFileVault failed: " + Reflect.Flatten((Exception)vault));
                return null;
            }

            if (!String.IsNullOrEmpty(user))
            {
                // get_Credentials 是 public、set_Credentials 是 internal（IL 实测
                // mdAssem=True）。无参 GetSetMethod() 只找 public setter，会返回
                // null 并把每个带口令的 vault 判成「不可写」——内网必崩。必须
                // GetSetMethod(true) 取非公开 setter，再显式 Invoke。
                PropertyInfo credProp = vaultType.GetProperty(
                    "Credentials", BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance);
                MethodInfo credSet = credProp == null ? null : credProp.GetSetMethod(true);
                if (credSet == null)
                {
                    _log.Line("CONFIG ERROR: MTDRemoteFileVault.Credentials property is missing or not writable");
                    return null;
                }
                try
                {
                    NetworkCredential cred = new NetworkCredential(user, _o.FtpPassword ?? "", "");
                    credSet.Invoke(vault, new object[] { cred });
                }
                catch (Exception ex)
                {
                    _log.Line("CONFIG ERROR: setting MTDRemoteFileVault.Credentials failed: " + Reflect.Flatten(ex));
                    return null;
                }
                _log.Line("vault credentials: user presented, password=" + (hasPassword ? "set" : "none"));
            }
            else
            {
                _log.Line("vault credentials: anonymous (no user)");
            }

            return vault;
        }

        // ------------------------------------------------------------------
        // fetch mode: vault-backed MTDFileObject -> local caller directory
        // ------------------------------------------------------------------
        private int RunFetch(object provider, object vault)
        {
            Type fileType = Reflect.FindType(_types, "MTDFileObject");
            if (fileType == null)
            {
                _log.Line("MTDFileObject not found");
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }
            MethodInfo save = FindFileResolveMethod(fileType, vault);
            if (save == null)
            {
                // Older builds may expose only Save(IMTDFileVault, ...).
                save = FindFileSaveMethod(fileType, vault);
            }
            if (save == null)
            {
                _log.Line("MTDFileObject.Resolve/Save(IMTDFileVault, IProgress, CancellationToken, long) not found");
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }
            _log.Line("fetch download method=" + save.Name);
            MethodInfo openRead = FindFileOpenReadMethod(fileType);

            string outDir;
            try
            {
                outDir = Path.GetFullPath(_o.FetchOutDir);
                Directory.CreateDirectory(outDir);
            }
            catch (Exception ex)
            {
                _log.Line("fetch output directory failed: " + Reflect.Flatten(ex));
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }

            List<string> ids;
            try
            {
                ids = ReadFetchIds(_o.FetchFiles);
            }
            catch (Exception ex)
            {
                _log.Line("cannot read MUP_SEND_FETCH_FILES: " + Reflect.Flatten(ex));
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }
            if (ids.Count == 0)
            {
                _log.Line("fetch requested no file ids");
                EmitResult(false, ExitCodes.ConfigError, "config_error", -1, -1, -1);
                return ExitCodes.ConfigError;
            }

            EmitStage("fetch", true, "requested " + ids.Count + " file(s); output " + outDir);
            int okCount = 0;
            int failCount = 0;
            HashSet<string> usedNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            for (int i = 0; i < ids.Count; i++)
            {
                string id = ids[i];
                object file = ProviderFirstOrDefault(provider, fileType, id);
                if (file == null)
                {
                    EmitFetch(id, null, null, -1, -1, -1, false,
                        "file row not found in the MUP database");
                    failCount++;
                    continue;
                }

                string displayName = AsString(Reflect.GetProp(file, "DisplayName"));
                string remotePath = AsString(Reflect.GetProp(file, "Path"));
                long expectedSize = AsLong(Reflect.GetProp(file, "Size"));
                int remoteStatus = AsInt(Reflect.GetProp(file, "RemoteStatus"));

                string baseName = SafeFileName(displayName);
                if (baseName == null) baseName = SafeFileName(remotePath);
                if (baseName == null) baseName = "result_" + SafeId(id) + ".bin";
                string name = UniqueName(baseName, id, usedNames);
                string target = Path.Combine(outDir, name);

                if (remoteStatus != 0)
                {
                    EmitFetch(id, name, null, -1, expectedSize, remoteStatus, false,
                        "remote status " + remoteStatus + " is not Alive(0); the vault copy is not available");
                    failCount++;
                    continue;
                }
                if (File.Exists(target) && !_o.FetchOverwrite)
                {
                    EmitFetch(id, name, target, -1, expectedSize, remoteStatus, false,
                        "local file already exists (set MUP_SEND_FETCH_OVERWRITE=1 to replace it)");
                    failCount++;
                    continue;
                }

                string copyError = null;
                long localSize = -1;
                string temp = target + ".part";
                try
                {
                    // Resolve() is the framework's download primitive (Save() is
                    // the upload primitive and returned true without fetching in
                    // our local verification). OpenRead() alone only sees an
                    // existing local cache.
                    object saved = save.Invoke(file, new object[] { vault, null, CancellationToken.None, (long)0 });
                    if (saved is bool && !(bool)saved)
                    {
                        copyError = "MTDFileObject." + save.Name + "(vault) returned false";
                    }
                    else if (String.Equals(save.Name, "Resolve", StringComparison.OrdinalIgnoreCase)
                             && StillNeedsDownload(file))
                    {
                        copyError = "MTDFileObject.Resolve(vault) did not fetch the file "
                            + "(vault source missing or download rejected); see fetch_host.log";
                    }
                    else
                    {
                        Stream source = null;
                        if (openRead != null)
                        {
                            source = openRead.Invoke(file, null) as Stream;
                        }
                        if (source != null)
                        {
                            using (source)
                            using (FileStream fs = new FileStream(temp, FileMode.Create, FileAccess.Write))
                            {
                                source.CopyTo(fs);
                            }
                        }
                        else
                        {
                            string cached = TryLocalCachePath(vault, remotePath);
                            if (cached == null)
                            {
                                copyError = "OpenRead returned no stream and the local cache path for the vault copy does not exist";
                            }
                            else
                            {
                                File.Copy(cached, temp, true);
                            }
                        }
                        if (copyError == null)
                        {
                            localSize = new FileInfo(temp).Length;
                            if (expectedSize >= 0 && localSize != expectedSize)
                            {
                                // Validate the temp copy BEFORE touching target:
                                // overwrite mode must never lose the old good file
                                // because the vault served a truncated copy.
                                copyError = "size mismatch: downloaded " + localSize
                                    + " bytes, database says " + expectedSize;
                            }
                            else if (File.Exists(target))
                            {
                                // Replace atomically on the same volume. If it
                                // fails, target is left unchanged and the temp
                                // file is removed in finally.
                                File.Replace(temp, target, null);
                            }
                            else
                            {
                                File.Move(temp, target);
                            }
                        }
                    }
                }
                catch (TargetInvocationException tie)
                {
                    copyError = Reflect.Flatten(tie.InnerException ?? tie);
                }
                catch (Exception ex)
                {
                    copyError = Reflect.Flatten(ex);
                }
                finally
                {
                    try { if (File.Exists(temp)) File.Delete(temp); }
                    catch (Exception) { }
                }

                bool sizeOk = copyError == null;
                if (copyError != null)
                {
                    EmitFetch(id, name, null, localSize, expectedSize, remoteStatus, false, copyError);
                    failCount++;
                    continue;
                }

                EmitFetch(id, name, target, localSize, expectedSize, remoteStatus, sizeOk, null);
                okCount++;
            }

            EmitFetchSummary(ids.Count, okCount, failCount, outDir);
            if (failCount == 0)
            {
                EmitResult(true, ExitCodes.Success, "success", -1, -1, -1);
                return ExitCodes.Success;
            }
            EmitResult(false, ExitCodes.RuntimeError, "fetch_failed", -1, -1, -1);
            return ExitCodes.RuntimeError;
        }

        private static MethodInfo FindFileResolveMethod(Type fileType, object vault)
        {
            MethodInfo[] methods = fileType.GetMethods(BindingFlags.Public | BindingFlags.Instance);
            for (int i = 0; i < methods.Length; i++)
            {
                if (methods[i].Name != "Resolve") continue;
                ParameterInfo[] ps = methods[i].GetParameters();
                if (ps.Length != 4) continue;
                if (!ps[0].ParameterType.IsInstanceOfType(vault)) continue;
                if (ps[2].ParameterType != typeof(CancellationToken)) continue;
                if (ps[3].ParameterType != typeof(long)) continue;
                return methods[i];
            }
            return null;
        }

        private static bool StillNeedsDownload(object file)
        {
            try
            {
                object value = Reflect.GetProp(file, "NeedsDownload");
                return value is bool && (bool)value;
            }
            catch (Exception)
            {
                return false;
            }
        }

        private static MethodInfo FindFileSaveMethod(Type fileType, object vault)
        {
            MethodInfo[] methods = fileType.GetMethods(BindingFlags.Public | BindingFlags.Instance);
            for (int i = 0; i < methods.Length; i++)
            {
                if (methods[i].Name != "Save") continue;
                ParameterInfo[] ps = methods[i].GetParameters();
                if (ps.Length != 4) continue;
                if (!ps[0].ParameterType.IsInstanceOfType(vault)) continue;
                if (ps[2].ParameterType != typeof(CancellationToken)) continue;
                if (ps[3].ParameterType != typeof(long)) continue;
                return methods[i];
            }
            return null;
        }

        private static MethodInfo FindFileOpenReadMethod(Type fileType)
        {
            MethodInfo[] methods = fileType.GetMethods(BindingFlags.Public | BindingFlags.Instance);
            for (int i = 0; i < methods.Length; i++)
            {
                if (methods[i].Name != "OpenRead") continue;
                if (methods[i].GetParameters().Length != 0) continue;
                if (!typeof(Stream).IsAssignableFrom(methods[i].ReturnType)) continue;
                return methods[i];
            }
            return null;
        }

        private static List<string> ReadFetchIds(string spec)
        {
            List<string> ids = new List<string>();
            string text = spec;
            if (text.StartsWith("@", StringComparison.Ordinal))
            {
                text = File.ReadAllText(text.Substring(1));
            }
            string[] parts = text.Split(
                new char[] { ';', ',', '\r', '\n', '\t' },
                StringSplitOptions.RemoveEmptyEntries);
            for (int i = 0; i < parts.Length; i++)
            {
                string id = parts[i].Trim();
                if (id.Length == 0) continue;
                bool seen = false;
                for (int j = 0; j < ids.Count; j++)
                {
                    if (String.Equals(ids[j], id, StringComparison.OrdinalIgnoreCase))
                    {
                        seen = true;
                        break;
                    }
                }
                if (!seen) ids.Add(id);
            }
            return ids;
        }

        private static string SafeFileName(string raw)
        {
            if (String.IsNullOrEmpty(raw)) return null;
            string leaf = Path.GetFileName(raw);
            if (String.IsNullOrEmpty(leaf)) return null;
            char[] invalid = Path.GetInvalidFileNameChars();
            StringBuilder sb = new StringBuilder(leaf.Length);
            for (int i = 0; i < leaf.Length; i++)
            {
                char c = leaf[i];
                bool bad = false;
                for (int j = 0; j < invalid.Length; j++)
                {
                    if (invalid[j] == c)
                    {
                        bad = true;
                        break;
                    }
                }
                sb.Append(bad ? '_' : c);
            }
            string clean = sb.ToString().Trim().TrimEnd('.');
            if (clean.Length == 0 || clean == "." || clean == "..") return null;
            return clean;
        }

        private static string SafeId(string raw)
        {
            if (String.IsNullOrEmpty(raw)) return "file";
            StringBuilder sb = new StringBuilder(raw.Length);
            for (int i = 0; i < raw.Length; i++)
            {
                char c = raw[i];
                bool ok = (c >= '0' && c <= '9')
                    || (c >= 'a' && c <= 'z')
                    || (c >= 'A' && c <= 'Z')
                    || c == '-';
                if (ok) sb.Append(c);
            }
            string clean = sb.ToString();
            return clean.Length == 0 ? "file" : clean;
        }

        private static string UniqueName(string name, string id, HashSet<string> used)
        {
            string candidate = name;
            if (used.Contains(candidate))
            {
                string suffix = SafeId(id);
                if (suffix.Length > 8) suffix = suffix.Substring(0, 8);
                candidate = Path.GetFileNameWithoutExtension(name) + "_" + suffix
                    + Path.GetExtension(name);
            }
            string stem = Path.GetFileNameWithoutExtension(candidate);
            string ext = Path.GetExtension(candidate);
            int n = 2;
            while (used.Contains(candidate))
            {
                candidate = stem + "_" + n.ToString(CultureInfo.InvariantCulture) + ext;
                n++;
            }
            used.Add(candidate);
            return candidate;
        }

        private static string TryLocalCachePath(object vault, string remotePath)
        {
            if (String.IsNullOrEmpty(remotePath)) return null;
            object raw = Reflect.GetProp(vault, "Local");
            // Local is a bool flag on both shipped vault types; the cache root is
            // a string or a DirectoryInfo when the vault exposes one. Never turn
            // the flag's "True"/"False" into a path.
            if (raw == null || raw is bool) return null;
            string root = raw as string;
            if (root == null)
            {
                FileSystemInfo info = raw as FileSystemInfo;
                if (info != null) root = info.FullName;
            }
            if (String.IsNullOrEmpty(root)) return null;
            string relative = remotePath.Replace('/', Path.DirectorySeparatorChar)
                .TrimStart(Path.DirectorySeparatorChar);
            // Files.Path is data from the database; never let an absolute path
            // or a .. segment read outside the vault cache root.
            if (Path.IsPathRooted(relative)) return null;
            string[] parts = relative.Split(Path.DirectorySeparatorChar);
            for (int i = 0; i < parts.Length; i++)
            {
                if (parts[i] == "..") return null;
            }
            try
            {
                string rootFull = Path.GetFullPath(root);
                string candidate = Path.GetFullPath(Path.Combine(rootFull, relative));
                string prefix = rootFull.TrimEnd(Path.DirectorySeparatorChar)
                    + Path.DirectorySeparatorChar;
                if (!candidate.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    return null;
                return File.Exists(candidate) ? candidate : null;
            }
            catch (Exception)
            {
                return null;
            }
        }

        private static string AsString(object value)
        {
            if (value == null) return null;
            string s = value as string;
            if (s != null) return s;
            return Convert.ToString(value, CultureInfo.InvariantCulture);
        }

        private static long AsLong(object value)
        {
            if (value == null) return -1;
            try { return Convert.ToInt64(value, CultureInfo.InvariantCulture); }
            catch (Exception) { return -1; }
        }

        private static int AsInt(object value)
        {
            if (value == null) return -1;
            try { return Convert.ToInt32(value, CultureInfo.InvariantCulture); }
            catch (Exception) { return -1; }
        }

        private object BuildContainer(object provider, object vault)
        {
            Type containerType = Reflect.FindType(_types, "MTDManagerContainer");
            Type computationType = Reflect.FindType(_types, "MTDManagerComputationObjects");
            Type filesType = Reflect.FindType(_types, "MTDManagerFiles");
            if (containerType == null || computationType == null || filesType == null)
            {
                _log.Line("MTDManagerContainer / MTDManagerComputationObjects / MTDManagerFiles not found");
                return null;
            }
            object container = Reflect.New(containerType, new object[] { provider });
            if (container is Exception)
            {
                _log.Line("MTDManagerContainer failed: " + Reflect.Flatten((Exception)container));
                return null;
            }
            object computationManager = Reflect.New(computationType, new object[] { provider });
            if (computationManager is Exception)
            {
                _log.Line("MTDManagerComputationObjects failed: " + Reflect.Flatten((Exception)computationManager));
                return null;
            }
            object filesManager = Reflect.New(filesType, new object[] { provider, vault, null });
            if (filesManager is Exception)
            {
                _log.Line("MTDManagerFiles failed: " + Reflect.Flatten((Exception)filesManager));
                return null;
            }

            try
            {
                MethodInfo add = null;
                MethodInfo[] methods = containerType.GetMethods(BindingFlags.Public | BindingFlags.Instance);
                for (int i = 0; i < methods.Length; i++)
                {
                    if (methods[i].Name != "Add") continue;
                    ParameterInfo[] ps = methods[i].GetParameters();
                    if (ps.Length == 1 && ps[0].ParameterType.IsArray)
                    {
                        add = methods[i];
                        break;
                    }
                }
                if (add == null) throw new InvalidOperationException("MTDManagerContainer.Add(array) not found");
                Type elementType = add.GetParameters()[0].ParameterType.GetElementType();
                // The manager array MUST be a strongly typed IMTDManagerBase[].
                Array managers = Array.CreateInstance(elementType, 2);
                managers.SetValue(computationManager, 0);
                managers.SetValue(filesManager, 1);
                add.Invoke(container, new object[] { managers });
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("MTDManagerContainer.Add failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return null;
            }
            catch (Exception ex)
            {
                _log.Line("MTDManagerContainer.Add failed: " + Reflect.Flatten(ex));
                return null;
            }
            return container;
        }

        private object[] BuildHpc()
        {
            Type settingsType = Reflect.FindType(_types, "MUPConfigurationHPCSettings");
            Type versionType = Reflect.FindType(_types, "HPCVersion");
            Type apiModeType = Reflect.FindType(_types, "HPCAPIMode");
            Type factoryType = Reflect.FindType(_types, "HPCJobProviderFactory");
            if (settingsType == null || versionType == null || apiModeType == null || factoryType == null)
            {
                _log.Line("HPC types not found (MUPConfigurationHPCSettings / HPCVersion / HPCAPIMode / HPCJobProviderFactory)");
                return null;
            }

            object version = ParseEnum(versionType, _o.HpcVersion);
            if (version == null) return null;
            object apiMode = ParseEnum(apiModeType, _o.HpcApiMode);
            if (apiMode == null) return null;

            object settings = Reflect.New(settingsType, new object[0]);
            if (settings is Exception)
            {
                _log.Line("MUPConfigurationHPCSettings failed: " + Reflect.Flatten((Exception)settings));
                return null;
            }

            try
            {
                SetIfPresent(settingsType, settings, "IsLocal", false);
                SetIfPresent(settingsType, settings, "Url", _o.HpcUrl);
                SetIfPresent(settingsType, settings, "WebSocketPort", 0);
                SetIfPresent(settingsType, settings, "ExePath", "%MUPHPCRUNNERPATH%\\MUPHPCRunner.exe");
                SetIfPresent(settingsType, settings, "JobTemplate", _o.HpcTemplate);
                SetIfPresent(settingsType, settings, "Login", _o.HpcLogin);
                // The Password property stores the encrypted form. SetPassword
                // takes the plain text and encrypts it; assigning the property
                // directly makes GetUserParam fail with a base64 error.
                MethodInfo setPassword = settingsType.GetMethod("SetPassword", BindingFlags.Public | BindingFlags.Instance, null, new Type[] { typeof(string) }, null);
                if (setPassword != null) setPassword.Invoke(settings, new object[] { _o.HpcPassword });
                else SetIfPresent(settingsType, settings, "Password", _o.HpcPassword);
                SetIfPresent(settingsType, settings, "Version", version);
                SetIfPresent(settingsType, settings, "APIMode", apiMode);
            }
            catch (Exception ex)
            {
                _log.Line("cannot apply the HPC settings: " + Reflect.Flatten(ex));
                return null;
            }

            object parameter = null;
            try
            {
                parameter = settingsType.GetMethod("GetUserParam").Invoke(settings, null);
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("GetUserParam failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return null;
            }
            catch (Exception ex)
            {
                _log.Line("GetUserParam failed: " + Reflect.Flatten(ex));
                return null;
            }
            if (parameter == null)
            {
                _log.Line("GetUserParam returned null");
                return null;
            }

            object factory = Reflect.New(factoryType, new object[] { parameter });
            if (factory is Exception)
            {
                _log.Line("HPCJobProviderFactory failed: " + Reflect.Flatten((Exception)factory));
                return null;
            }
            return new object[] { parameter, factory };
        }

        private object ParseEnum(Type enumType, string name)
        {
            try
            {
                string[] names = Enum.GetNames(enumType);
                for (int i = 0; i < names.Length; i++)
                {
                    if (String.Equals(names[i], name, StringComparison.OrdinalIgnoreCase))
                    {
                        return Enum.Parse(enumType, names[i]);
                    }
                }
                _log.Line("enum " + enumType.FullName + " has no member '" + name + "' (known: " + String.Join(", ", names) + ")");
                return null;
            }
            catch (Exception ex)
            {
                _log.Line("enum " + enumType.FullName + " parse failed: " + ex.Message);
                return null;
            }
        }

        private void SetIfPresent(Type type, object instance, string property, object value)
        {
            PropertyInfo p = type.GetProperty(property, BindingFlags.Public | BindingFlags.Instance);
            if (p == null || !p.CanWrite) return;
            p.SetValue(instance, value, null);
        }

        private bool RegisterLogin(object provider)
        {
            Type userType = Reflect.FindType(_types, "MUPUserObject");
            Type identityType = Reflect.FindType(_types, "MTDUserAuthIdentity");
            Type principalType = Reflect.FindType(_types, "MTDAuthPrincipal");
            Type currentUserType = Reflect.FindType(_types, "MTDApplicationAuthenticatedUser");
            if (userType == null || identityType == null || principalType == null)
            {
                _log.Line("identity types not found (MUPUserObject / MTDUserAuthIdentity / MTDAuthPrincipal)");
                return false;
            }

            object user = null;
            try
            {
                MethodInfo first = FirstOrDefaultMethod();
                if (first == null) throw new InvalidOperationException("IMTDDataProvider.FirstOrDefault not found");
                MethodInfo generic = first.MakeGenericMethod(new Type[] { userType });
                ParameterExpression parameter = Expression.Parameter(userType, "x");
                LambdaExpression predicate = Expression.Lambda(
                    Expression.Equal(Expression.Property(parameter, "Login"), Expression.Constant(_o.Login, typeof(string))),
                    new ParameterExpression[] { parameter });
                user = generic.Invoke(provider, new object[] { predicate });
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("user lookup failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return false;
            }
            catch (Exception ex)
            {
                _log.Line("user lookup failed: " + Reflect.Flatten(ex));
                return false;
            }
            if (user == null)
            {
                _log.Line("user not found for login: " + _o.Login);
                return false;
            }

            object identity = Reflect.New(identityType, new object[] { user });
            if (identity is Exception)
            {
                _log.Line("identity construction failed: " + Reflect.Flatten((Exception)identity));
                return false;
            }
            object principal = Reflect.New(principalType, new object[0]);
            if (principal is Exception)
            {
                _log.Line("principal construction failed: " + Reflect.Flatten((Exception)principal));
                return false;
            }
            try
            {
                principalType.GetMethod("RegisterIdentity").Invoke(principal, new object[] { identity });
                Thread.CurrentPrincipal = principal as IPrincipal;
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("RegisterIdentity failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return false;
            }
            catch (Exception ex)
            {
                _log.Line("RegisterIdentity failed: " + Reflect.Flatten(ex));
                return false;
            }

            if (currentUserType != null)
            {
                try
                {
                    object current = currentUserType.GetMethod("GetCurrentUser").Invoke(null, null);
                    if (current == null)
                    {
                        _log.Line("MTDApplicationAuthenticatedUser.GetCurrentUser() returned null");
                        return false;
                    }
                    _log.Line("authenticated user: " + Reflect.GetProp(current, "Name"));
                }
                catch (Exception ex)
                {
                    _log.Line("GetCurrentUser check failed: " + Reflect.Flatten(ex));
                    return false;
                }
            }
            return true;
        }

        private object FetchCase(object provider)
        {
            Type caseType = Reflect.FindType(_types, "MTDCTSCaseObject");
            if (caseType == null) return null;
            try
            {
                MethodInfo first = FirstOrDefaultMethod();
                if (first == null) return null;
                MethodInfo generic = first.MakeGenericMethod(new Type[] { caseType });
                ParameterExpression parameter = Expression.Parameter(caseType, "x");
                LambdaExpression predicate = Expression.Lambda(
                    Expression.Equal(Expression.Property(parameter, "Id"), Expression.Constant(_o.CaseId, typeof(string))),
                    new ParameterExpression[] { parameter });
                return generic.Invoke(provider, new object[] { predicate });
            }
            catch (Exception ex)
            {
                _log.Line("case lookup failed: " + Reflect.Flatten(ex));
                return null;
            }
        }

        private MethodInfo FirstOrDefaultMethod()
        {
            Type providerInterface = Reflect.FindType(_types, "IMTDDataProvider");
            if (providerInterface == null) return null;
            MethodInfo[] methods = providerInterface.GetMethods(BindingFlags.Public | BindingFlags.Instance);
            for (int i = 0; i < methods.Length; i++)
            {
                if (methods[i].Name == "FirstOrDefault" && methods[i].IsGenericMethodDefinition) return methods[i];
            }
            return null;
        }

        private object ProviderFirstOrDefault(object provider, Type entityType, string id)
        {
            try
            {
                MethodInfo first = FirstOrDefaultMethod();
                if (first == null) return null;
                MethodInfo generic = first.MakeGenericMethod(new Type[] { entityType });
                ParameterExpression parameter = Expression.Parameter(entityType, "x");
                LambdaExpression predicate = Expression.Lambda(
                    Expression.Equal(Expression.Property(parameter, "Id"), Expression.Constant(id, typeof(string))),
                    new ParameterExpression[] { parameter });
                return generic.Invoke(provider, new object[] { predicate });
            }
            catch (Exception ex)
            {
                _log.Line("provider lookup for " + entityType.Name + " failed: " + Reflect.Flatten(ex));
                return null;
            }
        }

        private object FindInCaseResults(Type entityType, string id)
        {
            if (_caseObj == null) return null;
            List<object> items = Reflect.ToList(Reflect.GetProp(_caseObj, "Results"));
            for (int i = 0; i < items.Count; i++)
            {
                object item = items[i];
                if (item == null) continue;
                if (!entityType.IsInstanceOfType(item)) continue;
                object itemId = Reflect.GetProp(item, "Id");
                if (itemId != null && String.Equals(itemId.ToString(), id, StringComparison.OrdinalIgnoreCase)) return item;
            }
            return null;
        }
        // ------------------------------------------------------------------
        // subject resolution
        // ------------------------------------------------------------------
        private object ResolveCfdSubject(object provider, string subjectToken,
            out string id, out string name, out string compId, out string origin)
        {
            id = "";
            name = "";
            compId = "";
            origin = "";

            Type cfdType = Reflect.FindType(_types, "DASCFDObject");
            if (cfdType == null)
            {
                _log.Line("DASCFDObject not found");
                return null;
            }

            object providerKnown = ProviderFirstOrDefault(provider, cfdType, subjectToken);
            object fromCase = FindInCaseResults(cfdType, subjectToken);

            object subject = fromCase;
            origin = fromCase != null ? "case.Results" : (providerKnown != null ? "provider" : "none");

            if (subject == null && providerKnown != null)
            {
                subject = providerKnown;
                origin = "provider";
            }
            if (subject == null)
            {
                _log.Line("CFD object not found. subject=" + subjectToken + " case=" + _o.CaseId);
                return null;
            }

            // The DataContainer must be the CFD's own dbo.CFD row. Never share one
            // instance between CFDs: the model declares 1:0..1 and the final EF
            // save fails with a MTDCFDObject_DataContainer multiplicity violation.
            // The rest of the case is patched once by PrepareCaseCfdContainers.
            bool strict = !_o.NoSubmit && !_o.DiagGraph;
            object container = Reflect.GetProp(subject, "DataContainer");
            if (container == null)
            {
                object own = ResolveOwnCfdContainer(provider, subject);
                if (own != null)
                {
                    Reflect.SetProp(subject, "DataContainer", own);
                    _log.Line("loaded DataContainer for the CFD subject from its own dbo.CFD row");
                }
                else if (strict)
                {
                    _log.Line("ERROR CFD subject " + String.Concat(Reflect.GetProp(subject, "Id"))
                        + " has no DataContainer and its own dbo.CFD row could not be resolved");
                    return null;
                }
            }

            Reflect.SetProp(subject, "IsLoaded", true);

            id = String.Concat(Reflect.GetProp(subject, "Id"));
            compId = id;
            object n = Reflect.GetProp(subject, "Name");
            name = n == null ? "" : n.ToString();

            // Fail closed on the same CFD preconditions the Python layer checks.
            // The host is also used directly (README section 8), so it must not
            // rely on the caller for red line 10d.
            if (!CheckCfdReady(subject, compId)) return null;
            return subject;
        }

        // Safety net for the whole case, run once per process: PrepareCFDBase reads
        // DataContainer.ResultsFiles for every CFD of the case; a null container
        // makes Enumerable.Any throw. Fill each CFD with its OWN row (never a
        // shared instance) and fail closed in send mode if any row cannot be
        // resolved. Preparing this before the batch means one scan, not one per
        // subject.
        private bool PrepareCaseCfdContainers(object provider)
        {
            Type cfdType = Reflect.FindType(_types, "DASCFDObject");
            if (cfdType == null)
            {
                _log.Line("DASCFDObject not found");
                return false;
            }
            bool strict = !_o.NoSubmit && !_o.DiagGraph;
            int patched = 0;
            int unresolved = 0;
            string firstUnresolved = "";
            List<object> sharedCheck = new List<object>();
            List<object> items = Reflect.ToList(Reflect.GetProp(_caseObj, "Results"));
            for (int i = 0; i < items.Count; i++)
            {
                object item = items[i];
                if (item == null || !cfdType.IsInstanceOfType(item)) continue;
                object itemContainer = Reflect.GetProp(item, "DataContainer");
                if (itemContainer == null)
                {
                    object own = ResolveOwnCfdContainer(provider, item);
                    if (own != null && Reflect.SetProp(item, "DataContainer", own))
                    {
                        patched++;
                        itemContainer = own;
                    }
                    else
                    {
                        unresolved++;
                        if (firstUnresolved.Length == 0)
                        {
                            firstUnresolved = String.Concat(Reflect.GetProp(item, "Id"));
                        }
                    }
                }
                if (itemContainer != null) sharedCheck.Add(itemContainer);
            }
            if (patched > 0)
            {
                _log.Line("loaded own DataContainer for " + patched + " additional CFD object(s) of the case");
            }
            if (unresolved > 0)
            {
                _log.Line((strict ? "ERROR " : "WARN ") + unresolved
                    + " CFD object(s) still have no DataContainer (first: " + firstUnresolved
                    + "); their dbo.ComputationObject.CFD_Id is missing or points to no dbo.CFD row");
                if (strict) return false;
            }
            for (int i = 0; i < sharedCheck.Count; i++)
            {
                for (int j = i + 1; j < sharedCheck.Count; j++)
                {
                    if (Object.ReferenceEquals(sharedCheck[i], sharedCheck[j]))
                    {
                        _log.Line("ERROR two CFD objects of the case share one DataContainer instance; "
                            + "refusing to Add (EF 1:0..1 multiplicity violation)");
                        return false;
                    }
                }
            }
            return true;
        }

        // Resolve the CFD's own container row: dbo.ComputationObject.CFD_Id -> dbo.CFD.
        // Read-only. Returns null when the FK is missing or the row cannot be loaded;
        // callers must never substitute another CFD's container (EF 1:0..1).
        private object ResolveOwnCfdContainer(object provider, object cfd)
        {
            string compId = String.Concat(Reflect.GetProp(cfd, "Id"));
            if (String.IsNullOrEmpty(compId)) return null;
            Type containerType = Reflect.FindType(_types, "DASCFDObjectDataContainer");
            if (containerType == null)
            {
                _log.Line("DASCFDObjectDataContainer type not found; cannot resolve DataContainer for " + compId);
                return null;
            }
            string containerId = null;
            try
            {
                using (SqlConnection connection = new SqlConnection(_o.ConnectionString))
                {
                    connection.Open();
                    containerId = ScalarText(connection,
                        "SELECT TOP 1 CONVERT(nvarchar(36), CFD_Id) FROM dbo.ComputationObject WHERE Id=@id",
                        compId);
                }
            }
            catch (Exception ex)
            {
                _log.Line("DataContainer lookup failed for " + compId + ": " + Reflect.Flatten(ex));
                return null;
            }
            if (String.IsNullOrEmpty(containerId)) return null;
            object container = ProviderFirstOrDefault(provider, containerType, containerId);
            if (container == null)
            {
                _log.Line("dbo.CFD row " + containerId + " referenced by " + compId + " could not be loaded");
            }
            return container;
        }

        // Read-only CFD precondition check. Emits a preflight event for audit.
        private bool CheckCfdReady(object subject, string compId)
        {
            string cfdId = null;
            object v = Reflect.GetProp(subject, "CFD_Id");
            if (v != null) cfdId = v.ToString();

            int outputs = -1;
            int files = -1;
            bool ok = false;
            string note = "";
            try
            {
                using (SqlConnection connection = new SqlConnection(_o.ConnectionString))
                {
                    connection.Open();
                    if (String.IsNullOrEmpty(cfdId))
                    {
                        cfdId = ScalarText(connection,
                            "SELECT TOP 1 CONVERT(nvarchar(36), CFD_Id) FROM dbo.ComputationObject WHERE Id=@id",
                            compId);
                    }
                    if (String.IsNullOrEmpty(cfdId))
                    {
                        note = "ComputationObject.CFD_Id is null";
                    }
                    else
                    {
                        outputs = ScalarInt(connection,
                            "SELECT COUNT(*) FROM dbo.CFDOutputs WHERE CFD_Id=@id", cfdId);
                        files = ScalarInt(connection,
                            "SELECT COUNT(*) FROM dbo.CFDResultFiles WHERE CFDId=@id", cfdId);
                        bool strict = !_o.NoSubmit && !_o.DiagGraph;
                        ok = outputs == 1 && (!strict || files == 0);
                        if (outputs != 1)
                        {
                            note = "CFDOutputs must have exactly 1 row (got " + outputs + ")";
                        }
                        else if (strict && files > 0)
                        {
                            note = "CFD already has " + files
                                + " result file(s); refusing to re-send (red line 10d)";
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                note = "read-only preflight failed: " + Reflect.Flatten(ex);
            }

            _ev.Emit("{\"event\":\"preflight\",\"kind\":\"cfd\",\"compId\":" + Json.Str(compId)
                + ",\"cfdId\":" + Json.Str(cfdId)
                + ",\"outputsRows\":" + Json.Num(outputs)
                + ",\"resultFiles\":" + Json.Num(files)
                + ",\"alreadyHasResults\":" + Json.Bool(files > 0)
                + ",\"ok\":" + Json.Bool(ok) + "}");
            _log.Line("CFD pre-flight: compId=" + compId + " cfdId=" + cfdId
                + " outputsRows=" + outputs + " resultFiles=" + files + " ok=" + ok);
            if (!ok) _log.Line("CFD precondition failed: " + note);
            return ok;
        }

        private object ResolveWraSubject(object provider, string subjectToken, out string id, out string name, out string compId,
            out int synthesisNumber, out string origin, out string wraAnalysisId)
        {
            id = "";
            name = "";
            compId = "";
            synthesisNumber = -1;
            origin = "";
            wraAnalysisId = "";

            Type wraType = Reflect.FindType(_types, "MTDWRAAnalysisObject");
            if (wraType == null)
            {
                _log.Line("MTDWRAAnalysisObject not found");
                return null;
            }

            string lookupId = subjectToken;
            object providerKnown = ProviderFirstOrDefault(provider, wraType, lookupId);
            object fromCase = FindInCaseResults(wraType, lookupId);

            if (providerKnown == null && fromCase == null)
            {
                // The subject may be a WRAAnalysis.Id instead of the
                // ComputationObject.Id. Resolve it with a read only query.
                string[] resolved = ResolveWraBySql(lookupId);
                if (resolved != null)
                {
                    lookupId = resolved[0];
                    providerKnown = ProviderFirstOrDefault(provider, wraType, lookupId);
                    fromCase = FindInCaseResults(wraType, lookupId);
                    _log.Line("resolved the subject through the database: computationObjectId=" + resolved[1]);
                }
            }

            if (providerKnown == null && fromCase == null)
            {
                _log.Line("WRA object not found. subject=" + subjectToken + " case=" + _o.CaseId);
                return null;
            }

            // The instance that lives in case.Results carries the loaded case
            // as its parent, which is what WRAAnalysisController.Add needs
            // (caseTopo). It has to be loaded through the provider first.
            object subject = fromCase;
            origin = "case.Results";
            if (subject != null) LoadEntity(subject);

            if (subject == null)
            {
                subject = providerKnown;
                origin = "provider";
            }

            object container = Reflect.GetProp(subject, "DataContainer");
            if (container == null && providerKnown != null)
            {
                object known = Reflect.GetProp(providerKnown, "DataContainer");
                if (known != null)
                {
                    Reflect.SetProp(subject, "DataContainer", known);
                    _log.Line("patched DataContainer on the WRA subject from the provider known instance");
                }
            }

            Reflect.SetProp(subject, "IsLoaded", true);

            id = String.Concat(Reflect.GetProp(subject, "Id"));
            compId = id;
            object n = Reflect.GetProp(subject, "Name");
            name = n == null ? "" : n.ToString();
            synthesisNumber = Reflect.IntProp(subject, "SynthesisNumber");

            string[] sqlIds = ResolveWraBySql(id);
            if (sqlIds != null) wraAnalysisId = sqlIds[1];

            // Fail closed on the WRA preconditions that MUP itself relies on.
            int allCfds = Reflect.CountOf(Reflect.GetProp(subject, "AllCfds"));
            bool parametersOk = Reflect.GetProp(subject, "Parameters") != null;
            int resultFiles = Reflect.CountOf(Reflect.GetProp(subject, "ResultsFiles"));
            bool outputsOk = Reflect.GetProp(subject, "Outputs") != null;
            if (allCfds <= 0)
            {
                _log.Line("WRA precondition failed: AllCfds is empty");
                return null;
            }
            if (!parametersOk)
            {
                _log.Line("WRA precondition failed: Parameters is null");
                return null;
            }
            if (!outputsOk)
            {
                _log.Line("WRA precondition failed: Outputs is null");
                return null;
            }
            if (resultFiles > 0)
            {
                bool strict = !_o.NoSubmit && !_o.DiagGraph;
                if (strict)
                {
                    _log.Line("WRA precondition failed: ResultsFiles already holds " + resultFiles + " entry/entries (already computed?)");
                    return null;
                }
                // Same dry-run semantics as the CFD path: report it in the
                // subject event, but do not block a read-only assembly probe.
                _log.Line("WARNING WRA already has " + resultFiles
                    + " result file(s) (NOSUBMIT/DIAG: not blocking)");
            }
            return subject;
        }

        private void LoadEntity(object entity)
        {
            if (_provider == null || entity == null) return;
            try
            {
                Type providerInterface = Reflect.FindType(_types, "IMTDDataProvider");
                if (providerInterface == null) return;
                MethodInfo[] methods = providerInterface.GetMethods(BindingFlags.Public | BindingFlags.Instance);
                MethodInfo load = null;
                for (int i = 0; i < methods.Length; i++)
                {
                    if (methods[i].Name == "Load" && methods[i].IsGenericMethodDefinition) { load = methods[i]; break; }
                }
                if (load == null) return;
                MethodInfo generic = load.MakeGenericMethod(new Type[] { entity.GetType() });
                generic.Invoke(_provider, new object[] { entity });
                _log.Line("loaded the entity graph through the provider (" + entity.GetType().Name + ")");
            }
            catch (Exception ex)
            {
                _log.Line("provider.Load failed: " + Reflect.Flatten(ex));
            }
        }

        // Returns { computationObjectId, wraAnalysisId } or null.
        private string[] ResolveWraBySql(string value)
        {
            if (String.IsNullOrEmpty(value)) return null;
            const string sql = "SELECT TOP 1 Id, ComputationObject_Id FROM dbo.WRAAnalysis WHERE Id=@v OR ComputationObject_Id=@v";
            try
            {
                using (SqlConnection connection = new SqlConnection(_o.ConnectionString))
                {
                    connection.Open();
                    using (SqlCommand command = new SqlCommand(sql, connection))
                    {
                        command.Parameters.Add("@v", SqlDbType.NVarChar, 64);
                        command.Parameters["@v"].Value = value;
                        using (SqlDataReader reader = command.ExecuteReader())
                        {
                            if (!reader.Read()) return null;
                            string wraId = reader.IsDBNull(0) ? null : reader.GetValue(0).ToString();
                            string compId = reader.IsDBNull(1) ? null : reader.GetValue(1).ToString();
                            if (wraId == null && compId == null) return null;
                            return new string[] { compId == null ? "" : compId, wraId == null ? "" : wraId };
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                _log.Line("WRA id resolution query failed: " + Reflect.Flatten(ex));
                return null;
            }
        }

        private string ResolveWraAnalysisId(object subject, string compId, string subjectId)
        {
            string[] resolved = ResolveWraBySql(compId);
            if (resolved != null && resolved[1].Length > 0) return resolved[1];
            resolved = ResolveWraBySql(subjectId);
            if (resolved != null && resolved[1].Length > 0) return resolved[1];
            return "";
        }

        // ------------------------------------------------------------------
        // WRA pre-flight check (read only)
        // ------------------------------------------------------------------
        private int CheckWraCfdReady(string wraAnalysisId)
        {
            if (String.IsNullOrEmpty(wraAnalysisId))
            {
                _log.Line("pre-flight check skipped: the WRAAnalysis.Id could not be resolved");
                return -1;
            }
            const string sqlLinks = "SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs WHERE WRAAnalysis_Id=@id";
            const string sqlUnfinished =
                "SELECT COUNT(*) FROM dbo.WRAAnalysis_CFDs r " +
                "JOIN dbo.ComputationObject co ON co.Id=r.CFD_Id " +
                "LEFT JOIN dbo.CFDOutputs o ON o.CFD_Id=co.CFD_Id " +
                "WHERE r.WRAAnalysis_Id=@id " +
                // 实库「算完」形态是 ExecutionStatus=2 + ErrorCode=''（空串，不是 NULL）；
                // 旧谓词 `ErrorCode IS NOT NULL` 把每个算完的 CFD 都判成未完成（内网
                // 2026-11-30：16/16 全判未完成 → 发综合被前置硬挡）。空串按无错误；
                // ExecutionStatus 为 NULL 的行（判等未知）也按未完成处理。
                "AND (o.CFD_Id IS NULL OR ISNULL(o.ExecutionStatus,-1)<>2 " +
                "OR NULLIF(LTRIM(RTRIM(o.ErrorCode)),N'') IS NOT NULL)";

            try
            {
                int links;
                int unfinished;
                using (SqlConnection connection = new SqlConnection(_o.ConnectionString))
                {
                    connection.Open();
                    links = ScalarInt(connection, sqlLinks, wraAnalysisId);
                    unfinished = ScalarInt(connection, sqlUnfinished, wraAnalysisId);
                }
                _log.Line("WRA pre-flight: WRAAnalysis.Id=" + wraAnalysisId + " linkedCfds=" + links + " unfinishedCfds=" + unfinished);
                _ev.Emit("{\"event\":\"preflight\",\"kind\":\"wra\",\"wraAnalysisId\":" + Json.Str(wraAnalysisId)
                    + ",\"linkedCfds\":" + Json.Num(links)
                    + ",\"unfinishedCfds\":" + Json.Num(unfinished)
                    + ",\"ok\":" + Json.Bool(links > 0 && unfinished == 0) + "}");
                if (links <= 0)
                {
                    _log.Line("pre-flight failed: the synthesis has no linked CFD");
                    return 1;
                }
                if (unfinished != 0)
                {
                    _log.Line("pre-flight failed: " + unfinished + " linked CFD(s) are not computed yet");
                    return 2;
                }
                return 0;
            }
            catch (Exception ex)
            {
                _log.Line("pre-flight check failed: " + Reflect.Flatten(ex));
                _ev.Emit("{\"event\":\"preflight\",\"kind\":\"wra\",\"wraAnalysisId\":" + Json.Str(wraAnalysisId)
                    + ",\"ok\":false,\"error\":" + Json.Str(ex.Message) + "}");
                return -1;
            }
        }

        private int ScalarInt(SqlConnection connection, string sql, string id)
        {
            using (SqlCommand command = new SqlCommand(sql, connection))
            {
                command.Parameters.Add("@id", SqlDbType.NVarChar, 64);
                command.Parameters["@id"].Value = id;
                object value = command.ExecuteScalar();
                if (value == null || value == DBNull.Value) return 0;
                return Convert.ToInt32(value, CultureInfo.InvariantCulture);
            }
        }

        private string ScalarText(SqlConnection connection, string sql, string id)
        {
            using (SqlCommand command = new SqlCommand(sql, connection))
            {
                command.Parameters.Add("@id", SqlDbType.NVarChar, 64);
                command.Parameters["@id"].Value = id;
                object value = command.ExecuteScalar();
                if (value == null || value == DBNull.Value) return null;
                return value.ToString();
            }
        }
        // ------------------------------------------------------------------
        // controller helpers
        // ------------------------------------------------------------------
        private object BuildDispatcher()
        {
            Type dispatcherType = Reflect.FindType(_types, "MTDDispatcherController");
            if (dispatcherType == null)
            {
                _log.Line("MTDDispatcherController not found");
                return null;
            }
            object dispatcher = Reflect.New(dispatcherType, new object[] { TaskScheduler.Default, null });
            if (dispatcher is Exception)
            {
                _log.Line("MTDDispatcherController failed: " + Reflect.Flatten((Exception)dispatcher));
                return null;
            }
            return dispatcher;
        }

        private bool RegisterController(object dispatcher, object controller, bool isCfd)
        {
            Type computationType = Reflect.FindType(_types, "MTDComputationObject");
            Type targetType = Reflect.FindType(_types, isCfd ? "DASCFDObject" : "MTDWRAAnalysisObject");
            if (computationType == null || targetType == null)
            {
                _log.Line("controller registration types not found");
                return false;
            }
            try
            {
                MethodInfo register = null;
                MethodInfo[] methods = dispatcher.GetType().GetMethods(BindingFlags.Public | BindingFlags.Instance);
                for (int i = 0; i < methods.Length; i++)
                {
                    if (methods[i].Name == "RegisterController") { register = methods[i]; break; }
                }
                if (register == null) throw new InvalidOperationException("MTDDispatcherController.RegisterController not found");

                // The condition must be exactly Func<MTDComputationObject, bool>.
                ParameterExpression parameter = Expression.Parameter(computationType, "o");
                Expression body = Expression.TypeIs(parameter, targetType);
                LambdaExpression predicate = Expression.Lambda(body, new ParameterExpression[] { parameter });
                object condition = predicate.Compile();

                object result = register.Invoke(dispatcher, new object[] { controller, condition });
                bool ok = result is bool && (bool)result;
                _log.Line("RegisterController(" + controller.GetType().FullName + ", o is " + targetType.FullName + ") -> " + ok);
                return ok;
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("RegisterController failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return false;
            }
            catch (Exception ex)
            {
                _log.Line("RegisterController failed: " + Reflect.Flatten(ex));
                return false;
            }
        }

        private object FindElevationParent(object controller, out int parentCount)
        {
            parentCount = 0;
            try
            {
                MethodInfo method = Reflect.FindMethod(controller, "SafeParentsToList");
                if (method == null) return null;
                object list = method.Invoke(controller, null);
                List<object> parents = Reflect.ToList(list);
                _log.Line("SafeParentsToList() returned " + parents.Count + " parent controller(s)");
                object fallback = null;
                int usable = 0;
                for (int i = 0; i < parents.Count; i++)
                {
                    object parent = parents[i];
                    if (parent == null) continue;
                    usable++;
                    if (fallback == null) fallback = parent;
                    object computation = Reflect.GetProp(parent, "ComputationObject");
                    string typeName = computation == null ? parent.GetType().Name : computation.GetType().Name;
                    _log.Line("  parent[" + i + "] type=" + typeName + " status=" + Reflect.IntProp(parent, "Status")
                        + " finalStatus=" + Reflect.IntProp(parent, "FinalStatus")
                        + " hpcJobId=" + Reflect.IntProp(parent, "HPCJobId"));
                    if (typeName.IndexOf("Elevation", StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        parentCount = usable;
                        return parent;
                    }
                }
                parentCount = usable;
                // No type name says "Elevation". Guessing among several parents
                // could start the wrong computation, so only accept the
                // unambiguous single-parent case; otherwise fail closed.
                if (fallback != null && usable == 1)
                {
                    _log.Line("no parent type name contains 'Elevation'; using the single parent as the elevation candidate");
                    return fallback;
                }
                if (fallback != null)
                {
                    _log.Line("no parent type name contains 'Elevation' and there are "
                        + usable + " parents; refusing to guess which one submits the CFD");
                }
                return null;
            }
            catch (Exception ex)
            {
                _log.Line("SafeParentsToList failed: " + Reflect.Flatten(ex));
                return null;
            }
        }

        private bool StartController(object controller)
        {
            try
            {
                MethodInfo start = Reflect.FindMethodWithParams(controller, "Start", 2);
                if (start == null)
                {
                    _log.Line("the controller has no Start(bool, priority) method");
                    return false;
                }
                ParameterInfo[] ps = start.GetParameters();
                if (ps.Length != 2)
                {
                    _log.Line("unexpected Start signature with " + ps.Length + " parameter(s)");
                    return false;
                }
                object priority;
                try
                {
                    priority = Enum.Parse(ps[1].ParameterType, _o.Priority, true);
                }
                catch (ArgumentException)
                {
                    _log.Line("cannot map MUP_SEND_PRIORITY=" + _o.Priority
                        + " to " + ps[1].ParameterType.FullName + "; refusing to start");
                    return false;
                }
                _log.Line("Start(bool, " + ps[1].ParameterType.Name + ") with priority="
                    + priority.ToString());
                object result = start.Invoke(controller, new object[] { false, priority });
                return result is bool && (bool)result;
            }
            catch (TargetInvocationException tie)
            {
                _log.Line("Start failed: " + Reflect.Flatten(tie.InnerException ?? tie));
                return false;
            }
            catch (Exception ex)
            {
                _log.Line("Start failed: " + Reflect.Flatten(ex));
                return false;
            }
        }

        private int KeepAlive(List<CtlState> targets, CtlState elevation)
        {
            DateTime begin = DateTime.Now;
            int timeoutSeconds = _o.TimeoutMinutes * 60;
            bool timedOut = false;

            while (true)
            {
                int terminal = 0;
                int active = 0;
                for (int i = 0; i < targets.Count; i++)
                {
                    targets[i].Refresh();
                    if (targets[i].Terminal) terminal++;
                    if (targets[i].IsActive()) active++;
                }
                if (elevation != null) elevation.Refresh();

                int elapsed = (int)(DateTime.Now - begin).TotalSeconds;
                for (int i = 0; i < targets.Count; i++) EmitPoll(elapsed, targets[i]);
                if (elevation != null) EmitPoll(elapsed, elevation);

                if (terminal == targets.Count)
                {
                    _log.Line("all " + targets.Count + " subject(s) terminal after " + elapsed + "s");
                    break;
                }

                // Elevation is the CFD's required parent. If it has terminally
                // failed while no CFD was ever submitted, waiting for the full
                // timeout would just repeat the old "spin until 240 minutes"
                // failure mode. CFDs that are already active are still awaited.
                if (elevation != null && elevation.Terminal && !elevation.Ok && active == 0)
                {
                    _log.Line("elevation terminally failed before any CFD was submitted; "
                        + "elevation status=" + elevation.Status + " finalStatus=" + elevation.FinalStatus
                        + " hpcJobId=" + elevation.HpcJobId);
                    break;
                }

                if (elapsed >= timeoutSeconds)
                {
                    timedOut = true;
                    _log.Line("keep alive timed out after " + elapsed + "s with "
                        + (targets.Count - terminal) + " subject(s) still not terminal");
                    break;
                }

                Thread.Sleep(_o.PollSeconds * 1000);
            }

            int elapsedFinal = (int)(DateTime.Now - begin).TotalSeconds;
            int failed = 0;
            for (int i = 0; i < targets.Count; i++)
            {
                if (!targets[i].Terminal || !targets[i].Ok) failed++;
            }

            if (timedOut)
            {
                _log.Line("TIMEOUT after " + elapsedFinal + "s; not terminal: " + (targets.Count - CountTerminal(targets)));
                EmitResultWithSubjects(false, ExitCodes.Timeout, "timeout", targets, elevation);
                return ExitCodes.Timeout;
            }

            if (failed == 0)
            {
                EmitResultWithSubjects(true, ExitCodes.Success, "success", targets, elevation);
                return ExitCodes.Success;
            }

            _log.Line("TERMINAL FAILURE: " + failed + " of " + targets.Count + " subject(s) did not finish Ok");
            EmitResultWithSubjects(false, ExitCodes.TerminalFailure, "terminal_failure", targets, elevation);
            return ExitCodes.TerminalFailure;
        }

        private static int CountTerminal(List<CtlState> targets)
        {
            int n = 0;
            for (int i = 0; i < targets.Count; i++)
            {
                if (targets[i].Terminal) n++;
            }
            return n;
        }

        private string GraphExtra(object subject, bool isCfd)
        {
            StringBuilder sb = new StringBuilder();
            object parent = Reflect.GetProp(subject, "Parent");
            sb.Append("\"parentId\":").Append(Json.Str(parent == null ? null : String.Concat(Reflect.GetProp(parent, "Id"))));
            sb.Append(",\"parentType\":").Append(Json.Str(parent == null ? null : parent.GetType().FullName));
            sb.Append(",\"parentIsLoaded\":").Append(Json.Bool(parent != null && IsTrue(Reflect.GetProp(parent, "IsLoaded"))));
            sb.Append(",\"isLoaded\":").Append(Json.Bool(IsTrue(Reflect.GetProp(subject, "IsLoaded"))));
            sb.Append(",\"dataContainerOk\":").Append(Json.Bool(Reflect.GetProp(subject, "DataContainer") != null));
            if (isCfd)
            {
                sb.Append(",\"parametersOk\":").Append(Json.Bool(Reflect.GetProp(subject, "Parameters") != null));
            }
            else
            {
                sb.Append(",\"allCfds\":").Append(Json.Num(Reflect.CountOf(Reflect.GetProp(subject, "AllCfds"))));
                sb.Append(",\"parametersOk\":").Append(Json.Bool(Reflect.GetProp(subject, "Parameters") != null));
                sb.Append(",\"resultsFiles\":").Append(Json.Num(Reflect.CountOf(Reflect.GetProp(subject, "ResultsFiles"))));
                sb.Append(",\"outputsOk\":").Append(Json.Bool(Reflect.GetProp(subject, "Outputs") != null));
                sb.Append(",\"synthesisNumber\":").Append(Json.Num(Reflect.IntProp(subject, "SynthesisNumber")));
            }
            return sb.ToString();
        }

        private static bool IsTrue(object value)
        {
            if (value == null) return false;
            try { return Convert.ToBoolean(value, CultureInfo.InvariantCulture); }
            catch (Exception) { return false; }
        }
    }

    public static class Program
    {
        public static int Main(string[] args)
        {
            return new HostRunner().Run(args);
        }
    }
}