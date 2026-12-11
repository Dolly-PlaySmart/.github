// Batchmode entry points for the android-builder VM. run.sh copies this file into
// Assets/ZzAndroidBuilder/Editor/ for the build and removes it afterwards; it is never committed.
using System;
using System.IO;
using System.Linq;
using System.Reflection;
using UnityEditor;
using UnityEditor.Build;
using UnityEditor.Build.Reporting;
using UnityEngine;

public static class AndroidBuilderBatch
{
    private const BindingFlags Any = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static;
    private const string Tag = "[AndroidBuilder] ";

    private static Type Find(string fullName) =>
        AppDomain.CurrentDomain.GetAssemblies().Select(a => a.GetType(fullName, false)).FirstOrDefault(t => t != null);

    private static object Call(Type type, string method, params object[] args)
    {
        MethodInfo m = type.GetMethods(Any).First(x => x.Name == method && x.GetParameters().Length == args.Length);
        return m.Invoke(null, args);
    }

    private static string OutDir()
    {
        string dir = Environment.GetEnvironmentVariable("AB_OUT");
        if (string.IsNullOrEmpty(dir)) throw new InvalidOperationException("AB_OUT is not set");
        Directory.CreateDirectory(dir);
        return dir;
    }

    private static void Fail(int code, string message)
    {
        Debug.LogError(Tag + "FAIL " + message);
        EditorApplication.Exit(code);
    }

    // Android Resolver force resolve, then the Prepare Release baselines (app or game, plus the extension SDK).
    public static void Prepare()
    {
        try
        {
            Type resolver = Find("GooglePlayServices.PlayServicesResolver");
            if (resolver == null) { Fail(4, "PlayServicesResolver not found"); return; }
            MethodInfo sync = resolver.GetMethods(Any).First(m => m.Name == "ResolveSync" && m.GetParameters().Length == 1);
            if (!(bool)sync.Invoke(null, new object[] { true })) { Fail(4, "Android Resolver force resolve failed"); return; }
            AssetDatabase.SaveAssets();
            Debug.Log(Tag + "RESOLVE OK");

            int versionCode = PlayerSettings.Android.bundleVersionCode;
            string app = PlayerSettings.GetApplicationIdentifier(NamedBuildTarget.Android);
            Type appExporter = Find("RemoteStringsBaselineExporter");
            if (appExporter != null)
            {
                Type setup = Find("PlaySmartLocalizationSetup");
                int missing = (int)Call(setup, "CheckGlyphCoverage");
                if (missing > 0)
                {
                    if (!(bool)Call(appExporter, "RunSubsetScript")) { Fail(5, "font subset script failed"); return; }
                    AssetDatabase.Refresh(ImportAssetOptions.ForceUpdate);
                    Call(setup, "ClearCjkFontAssetData");
                    Call(setup, "SetupCjkFontFallbacks");
                    missing = (int)Call(setup, "CheckGlyphCoverage");
                    if (missing > 0) { Fail(5, $"fonts still miss {missing} characters"); return; }
                }
                string path = Path.Combine(OutDir(), $"remote-strings-baseline-{app}-{versionCode}.json");
                Debug.Log(Tag + Call(appExporter, "Export", path));
            }
            else
            {
                const string ns = "PlaySmart.Extension.Editor.Localization.";
                Type release = Find(ns + "PlaySmartRemoteCopyRelease");
                Type fonts = Find(ns + "PlaySmartCjkFonts");
                Type projectSetup = Find(ns + "PlaySmartLocalizationProjectSetup");
                if (release == null || fonts == null || projectSetup == null) { Fail(5, "extension SDK localization editor types not found"); return; }
                Call(projectSetup, "Ensure");
                string gameFolder = (string)fonts.GetField("GameFolder", Any).GetValue(null);
                string sdkFolder = (string)fonts.GetField("SdkFolder", Any).GetValue(null);
                bool fontsOk = (bool)Call(fonts, "Ensure", gameFolder, true, new[] { "UI", "PlaySmartSDK" });
                object[] checkArgs = { null };
                bool checkOk = (bool)release.GetMethod("CheckFonts", Any).Invoke(null, checkArgs);
                if (!fontsOk || !checkOk) { Fail(5, "fonts: " + checkArgs[0]); return; }

                string path = Path.Combine(OutDir(), $"remote-strings-baseline-{app}-{versionCode}.json");
                Debug.Log(Tag + Call(release, "Export", path, "UI", app, null, versionCode, gameFolder));

                var sdk = UnityEditor.PackageManager.PackageInfo.FindForAssetPath("Packages/gg.dolly.playsmart.extension.sdk");
                if (sdk != null)
                {
                    string sdkPath = Path.Combine(OutDir(), $"remote-strings-baseline-{sdk.name}-{sdk.version}.json");
                    Debug.Log(Tag + Call(release, "Export", sdkPath, "PlaySmartSDK", sdk.name, sdk.version, 0, sdkFolder));
                }
            }
            Debug.Log(Tag + "PREPARE OK");
        }
        catch (Exception e)
        {
            Fail(5, (e.InnerException ?? e).ToString());
        }
    }

    // Release AAB signed with the upload key. The passwords come from the environment (Secret Manager)
    // and are never serialized: Unity does not save keystore passwords in ProjectSettings.
    public static void Build()
    {
        try
        {
            string ksPass = Environment.GetEnvironmentVariable("AB_KS_PASS");
            string kaPass = Environment.GetEnvironmentVariable("AB_KA_PASS");
            if (string.IsNullOrEmpty(ksPass) || string.IsNullOrEmpty(kaPass)) { Fail(6, "keystore passwords are not set"); return; }
            EditorUserBuildSettings.buildAppBundle = true;
            EditorUserBuildSettings.development = false;
            EditorUserBuildSettings.exportAsGoogleAndroidProject = false;
            PlayerSettings.Android.useCustomKeystore = true;
            PlayerSettings.Android.keystorePass = ksPass;
            PlayerSettings.Android.keyaliasPass = kaPass;

            string app = PlayerSettings.GetApplicationIdentifier(NamedBuildTarget.Android);
            string[] scenes = EditorBuildSettings.scenes.Where(s => s.enabled).Select(s => s.path).ToArray();
            string path = Path.Combine(OutDir(), app + ".aab");
            Debug.Log($"{Tag}building {app} {PlayerSettings.bundleVersion} ({PlayerSettings.Android.bundleVersionCode}) scenes={scenes.Length} defines={PlayerSettings.GetScriptingDefineSymbols(NamedBuildTarget.Android)}");
            BuildReport report = BuildPipeline.BuildPlayer(new BuildPlayerOptions
            {
                scenes = scenes,
                locationPathName = path,
                target = BuildTarget.Android,
                targetGroup = BuildTargetGroup.Android,
                options = BuildOptions.None,
            });
            Debug.Log($"{Tag}BUILD {report.summary.result} size={report.summary.totalSize} errors={report.summary.totalErrors} time={report.summary.totalTime}");
            if (report.summary.result != BuildResult.Succeeded) EditorApplication.Exit(2);
        }
        catch (Exception e)
        {
            Fail(6, e.ToString());
        }
    }
}
