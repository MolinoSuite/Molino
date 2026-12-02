// The File Explorer right-click menu of Molino PDF (shell/molino-shell.cpp), asked the
// way File Explorer asks it: the COM class registered by the package, with the chosen
// files as an IShellItemArray. Used by scripts/app-check.ps1 (Add-Type).
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace MolinoCheck
{
    [ComImport, Guid("a08ce4d0-fa25-44ab-b57c-c7b1c323e0b9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IExplorerCommand
    {
        [PreserveSig] int GetTitle(IntPtr items, out IntPtr name);
        [PreserveSig] int GetIcon(IntPtr items, out IntPtr icon);
        [PreserveSig] int GetToolTip(IntPtr items, out IntPtr tip);
        [PreserveSig] int GetCanonicalName(out Guid guid);
        [PreserveSig] int GetState(IntPtr items, int okToBeSlow, out int state);
        [PreserveSig] int Invoke(IntPtr items, IntPtr bind);
        [PreserveSig] int GetFlags(out int flags);
        [PreserveSig] int EnumSubCommands(out IEnumExplorerCommand commands);
    }

    [ComImport, Guid("a88826f8-186f-4987-aade-ea0cef8fbfe8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IEnumExplorerCommand
    {
        [PreserveSig] int Next(int count, [MarshalAs(UnmanagedType.Interface)] out IExplorerCommand command, out int fetched);
        [PreserveSig] int Skip(int count);
        [PreserveSig] int Reset();
        [PreserveSig] int Clone(out IEnumExplorerCommand copy);
    }

    public static class Menu
    {
        const int ECS_HIDDEN = 2;
        const int ECF_HASSUBCOMMANDS = 1;
        const uint CLSCTX_LOCAL_SERVER = 4;
        static readonly Guid IID_IExplorerCommand = new Guid("a08ce4d0-fa25-44ab-b57c-c7b1c323e0b9");
        static readonly Guid IID_IShellItemArray = new Guid("b63ea76d-1f85-456f-a19c-48159efa858b");

        [DllImport("ole32.dll")]
        static extern int CoCreateInstance(ref Guid clsid, IntPtr outer, uint context, ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out IExplorerCommand command);

        [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
        static extern int SHParseDisplayName(string name, IntPtr bind, out IntPtr pidl, uint wanted, out uint attributes);

        [DllImport("shell32.dll")]
        static extern int SHCreateShellItemArrayFromIDLists(uint count, IntPtr[] pidls, out IntPtr items);

        [DllImport("ole32.dll")]
        static extern void CoTaskMemFree(IntPtr memory);

        static void Check(int hr, string what)
        {
            if (hr < 0) throw new InvalidOperationException(what + " failed: 0x" + hr.ToString("X8"));
        }

        static IntPtr Items(string[] paths)
        {
            var pidls = new IntPtr[paths.Length];
            for (int i = 0; i < paths.Length; i++)
            {
                uint attributes;
                Check(SHParseDisplayName(paths[i], IntPtr.Zero, out pidls[i], 0, out attributes), "SHParseDisplayName");
            }
            IntPtr items;
            Check(SHCreateShellItemArrayFromIDLists((uint)paths.Length, pidls, out items), "SHCreateShellItemArrayFromIDLists");
            foreach (var pidl in pidls) CoTaskMemFree(pidl);
            return items;
        }

        static string Title(IExplorerCommand command, IntPtr items)
        {
            IntPtr name;
            Check(command.GetTitle(items, out name), "GetTitle");
            string text = Marshal.PtrToStringUni(name);
            CoTaskMemFree(name);
            return text;
        }

        static IExplorerCommand Root(string clsid)
        {
            Guid id = new Guid(clsid);
            Guid iid = IID_IExplorerCommand;
            IExplorerCommand root;
            // Out of process, like File Explorer: Windows starts the package's COM surrogate.
            Check(CoCreateInstance(ref id, IntPtr.Zero, CLSCTX_LOCAL_SERVER, ref iid, out root), "CoCreateInstance");
            return root;
        }

        static List<IExplorerCommand> Children(IExplorerCommand root)
        {
            int flags;
            Check(root.GetFlags(out flags), "GetFlags");
            if ((flags & ECF_HASSUBCOMMANDS) == 0) throw new InvalidOperationException("The menu has no submenu.");
            IEnumExplorerCommand list;
            Check(root.EnumSubCommands(out list), "EnumSubCommands");
            var children = new List<IExplorerCommand>();
            while (true)
            {
                IExplorerCommand child;
                int fetched;
                if (list.Next(1, out child, out fetched) != 0 || fetched != 1) break;
                children.Add(child);
            }
            return children;
        }

        /// <summary>Whether Windows can start that menu at all (its DLL loads on this machine).</summary>
        public static bool Loads(string clsid)
        {
            Guid id = new Guid(clsid);
            Guid iid = IID_IExplorerCommand;
            IExplorerCommand root;
            if (CoCreateInstance(ref id, IntPtr.Zero, CLSCTX_LOCAL_SERVER, ref iid, out root) < 0) return false;
            Marshal.ReleaseComObject(root);
            return true;
        }

        /// <summary>What the menu shows for these files ("" if it is hidden).</summary>
        public static string Show(string clsid, string[] paths)
        {
            IntPtr items = Items(paths);
            try
            {
                IExplorerCommand root = Root(clsid);
                int state;
                Check(root.GetState(items, 1, out state), "GetState");
                if (state == ECS_HIDDEN) return "";
                var shown = new List<string>();
                foreach (var child in Children(root))
                {
                    Check(child.GetState(items, 1, out state), "GetState");
                    if (state != ECS_HIDDEN) shown.Add(Title(child, items));
                }
                return Title(root, items) + ": " + string.Join(", ", shown);
            }
            finally { Marshal.Release(items); }
        }

        /// <summary>Clicks the menu entry with that title for these files.</summary>
        public static void Click(string clsid, string[] paths, string title)
        {
            IntPtr items = Items(paths);
            try
            {
                foreach (var child in Children(Root(clsid)))
                {
                    if (Title(child, items) != title) continue;
                    Check(child.Invoke(items, IntPtr.Zero), "Invoke");
                    return;
                }
                throw new InvalidOperationException("No menu entry " + title + ".");
            }
            finally { Marshal.Release(items); }
        }
    }
}
