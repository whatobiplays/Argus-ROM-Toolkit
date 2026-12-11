#![cfg(unix)]

mod common;

use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::thread;
use std::time::{Duration, Instant};

#[cfg(all(target_os = "macos", feature = "test-support"))]
use argus_application::LocalFilesystemRootSelection;
use argus_application::{
    LibrarySourceAccess, LocalFilesystemProvider as LocalFilesystemProviderPort,
    RelativeSourceLocator,
};
use argus_infrastructure::local_filesystem::LocalFilesystemProvider as LocalFilesystemProviderImpl;

const CHILD_ENV: &str = "ARGUS_FIFO_REVALIDATION_CHILD";
const PATH_ENV: &str = "ARGUS_FIFO_REVALIDATION_PATH";
const PHASE_ENV: &str = "ARGUS_FIFO_REVALIDATION_PHASE_PATH";

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum FifoPhase {
    ParentStartingChild,
    ChildStarted,
    SourceCreated,
    AuthorizationCreationStarted,
    AuthorizationCreated,
    RootAdmissionStarted,
    RootAdmitted,
    SourceAccessCreationStarted,
    SourceAccessCreated,
    RootResolutionStarted,
    RootResolved,
    ReaderOpeningStarted,
    ReaderOpened,
    FifoInstallationStarted,
    FifoInstalled,
    RevalidationStarted,
    RevalidationCompleted,
    FifoOpenRejected,
    Unavailable,
}

impl FifoPhase {
    fn as_bytes(self) -> &'static [u8] {
        match self {
            Self::ParentStartingChild => b"parent_starting_child",
            Self::ChildStarted => b"child_started",
            Self::SourceCreated => b"source_created",
            Self::AuthorizationCreationStarted => b"authorization_start",
            Self::AuthorizationCreated => b"authorization_created",
            Self::RootAdmissionStarted => b"root_admission_started",
            Self::RootAdmitted => b"root_admitted",
            Self::SourceAccessCreationStarted => b"access_create_started",
            Self::SourceAccessCreated => b"access_created",
            Self::RootResolutionStarted => b"root_resolve_started",
            Self::RootResolved => b"root_resolved",
            Self::ReaderOpeningStarted => b"reader_open_started",
            Self::ReaderOpened => b"reader_opened",
            Self::FifoInstallationStarted => b"fifo_install_started",
            Self::FifoInstalled => b"fifo_installed",
            Self::RevalidationStarted => b"revalidation_started",
            Self::RevalidationCompleted => b"revalidation_completed",
            Self::FifoOpenRejected => b"fifo_open_rejected",
            Self::Unavailable => b"phase_unavailable",
        }
    }

    fn from_bytes(bytes: &[u8]) -> Self {
        match bytes {
            b"parent_starting_child" => Self::ParentStartingChild,
            b"child_started" => Self::ChildStarted,
            b"source_created" => Self::SourceCreated,
            b"authorization_start" => Self::AuthorizationCreationStarted,
            b"authorization_created" => Self::AuthorizationCreated,
            b"root_admission_started" => Self::RootAdmissionStarted,
            b"root_admitted" => Self::RootAdmitted,
            b"access_create_started" => Self::SourceAccessCreationStarted,
            b"access_created" => Self::SourceAccessCreated,
            b"root_resolve_started" => Self::RootResolutionStarted,
            b"root_resolved" => Self::RootResolved,
            b"reader_open_started" => Self::ReaderOpeningStarted,
            b"reader_opened" => Self::ReaderOpened,
            b"fifo_install_started" => Self::FifoInstallationStarted,
            b"fifo_installed" => Self::FifoInstalled,
            b"revalidation_started" => Self::RevalidationStarted,
            b"revalidation_completed" => Self::RevalidationCompleted,
            b"fifo_open_rejected" => Self::FifoOpenRejected,
            _ => Self::Unavailable,
        }
    }
}

/// Keeps the child-process timeout diagnostic to a fixed set of phase names.
fn write_phase(path: &Path, phase: FifoPhase) {
    fs::write(path, phase.as_bytes()).expect("write FIFO regression phase");
}

fn read_phase(path: &Path) -> FifoPhase {
    let Ok(metadata) = fs::metadata(path) else {
        return FifoPhase::Unavailable;
    };
    if metadata.len() > 32 {
        return FifoPhase::Unavailable;
    }
    fs::read(path)
        .map(|bytes| FifoPhase::from_bytes(&bytes))
        .unwrap_or(FifoPhase::Unavailable)
}

#[test]
fn fifo_phase_labels_are_bounded_and_round_trip() {
    let phases = [
        FifoPhase::ParentStartingChild,
        FifoPhase::ChildStarted,
        FifoPhase::SourceCreated,
        FifoPhase::AuthorizationCreationStarted,
        FifoPhase::AuthorizationCreated,
        FifoPhase::RootAdmissionStarted,
        FifoPhase::RootAdmitted,
        FifoPhase::SourceAccessCreationStarted,
        FifoPhase::SourceAccessCreated,
        FifoPhase::RootResolutionStarted,
        FifoPhase::RootResolved,
        FifoPhase::ReaderOpeningStarted,
        FifoPhase::ReaderOpened,
        FifoPhase::FifoInstallationStarted,
        FifoPhase::FifoInstalled,
        FifoPhase::RevalidationStarted,
        FifoPhase::RevalidationCompleted,
        FifoPhase::FifoOpenRejected,
        FifoPhase::Unavailable,
    ];

    for phase in phases {
        let label = phase.as_bytes();
        assert!(
            label.len() <= 32,
            "phase label exceeds the diagnostic bound"
        );
        assert_eq!(FifoPhase::from_bytes(label), phase);
    }
    assert_eq!(
        FifoPhase::from_bytes(b"unknown_phase"),
        FifoPhase::Unavailable
    );
}

#[test]
fn fifo_revalidation_returns_changed_without_blocking() {
    if std::env::var_os(CHILD_ENV).is_some() {
        run_fifo_revalidation_case();
        return;
    }

    let directory = tempfile::tempdir().expect("tempdir");
    let path = directory.path().join("source.bin");
    let phase_path = directory.path().join("phase");
    write_phase(&phase_path, FifoPhase::ParentStartingChild);
    let test_binary = std::env::current_exe().expect("test binary");
    let mut child = Command::new(test_binary)
        .arg("--exact")
        .arg("fifo_revalidation_returns_changed_without_blocking")
        .arg("--nocapture")
        .env(CHILD_ENV, "1")
        .env(PATH_ENV, path.as_os_str())
        .env(PHASE_ENV, phase_path.as_os_str())
        .spawn()
        .expect("spawn isolated FIFO regression");

    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        if let Some(status) = child.try_wait().expect("poll child") {
            assert!(
                status.success(),
                "isolated FIFO regression failed at {:?}: {status}",
                read_phase(&phase_path)
            );
            assert_eq!(read_phase(&phase_path), FifoPhase::FifoOpenRejected);
            return;
        }
        if Instant::now() >= deadline {
            let phase = read_phase(&phase_path);
            let _ = child.kill();
            let _ = child.wait();
            panic!("FIFO regression exceeded its deadline at {phase:?}");
        }
        thread::sleep(Duration::from_millis(10));
    }
}

fn run_fifo_revalidation_case() {
    let path = PathBuf::from(std::env::var_os(PATH_ENV).expect("FIFO path"));
    let phase_path = PathBuf::from(std::env::var_os(PHASE_ENV).expect("phase path"));
    write_phase(&phase_path, FifoPhase::ChildStarted);
    let root = path.parent().expect("FIFO root");
    fs::write(&path, b"source").expect("source file");
    write_phase(&phase_path, FifoPhase::SourceCreated);

    #[cfg(target_os = "macos")]
    write_phase(&phase_path, FifoPhase::AuthorizationCreationStarted);
    #[cfg(all(target_os = "macos", feature = "test-support"))]
    let (provider, selection) = {
        let root_text = root.to_string_lossy().into_owned();
        let provider =
            LocalFilesystemProviderImpl::default().with_test_bookmark_restoration_for_tests();
        let selection = LocalFilesystemRootSelection::macos_authorized(
            root_text.clone(),
            root_text.into_bytes(),
        );
        (provider, selection)
    };
    #[cfg(any(not(target_os = "macos"), not(feature = "test-support")))]
    let (provider, selection) = (
        LocalFilesystemProviderImpl::default(),
        common::selection(root),
    );
    #[cfg(target_os = "macos")]
    write_phase(&phase_path, FifoPhase::AuthorizationCreated);
    write_phase(&phase_path, FifoPhase::RootAdmissionStarted);
    let validated = provider.validate(&selection).expect("admit root");
    write_phase(&phase_path, FifoPhase::RootAdmitted);
    write_phase(&phase_path, FifoPhase::SourceAccessCreationStarted);
    let access = provider.open_source_access(validated.locator());
    write_phase(&phase_path, FifoPhase::SourceAccessCreated);
    write_phase(&phase_path, FifoPhase::RootResolutionStarted);
    let resolved = access.resolve_root().expect("resolve root");
    write_phase(&phase_path, FifoPhase::RootResolved);
    write_phase(&phase_path, FifoPhase::ReaderOpeningStarted);
    let reader = access
        .open_entry_reader(
            &resolved,
            &RelativeSourceLocator::from_provider("source.bin".to_owned()),
        )
        .expect("open source");
    write_phase(&phase_path, FifoPhase::ReaderOpened);

    fs::remove_file(&path).expect("remove source file");
    write_phase(&phase_path, FifoPhase::FifoInstallationStarted);
    let status = Command::new("mkfifo")
        .arg(&path)
        .status()
        .expect("create FIFO");
    assert!(status.success(), "mkfifo failed: {status}");
    write_phase(&phase_path, FifoPhase::FifoInstalled);

    write_phase(&phase_path, FifoPhase::RevalidationStarted);
    assert_eq!(reader.source_version_is_unchanged(), Ok(false));
    write_phase(&phase_path, FifoPhase::RevalidationCompleted);
    assert!(matches!(
        access.open_entry_reader(
            &resolved,
            &RelativeSourceLocator::from_provider("source.bin".to_owned()),
        ),
        Err(argus_application::SourceAccessError::UnsupportedOperation)
    ));
    write_phase(&phase_path, FifoPhase::FifoOpenRejected);
}
